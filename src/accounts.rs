use crate::database::{self, Database, DatabaseKind, Value};
use argon2::{
    password_hash::{rand_core::OsRng, PasswordHash, PasswordHasher, PasswordVerifier, SaltString},
    Argon2,
};
use serde::{Deserialize, Serialize};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum AccountError {
    #[error("username must be 3-32 lowercase letters, digits, underscores, or hyphens")]
    InvalidUsername,
    #[error("password must be at least 8 characters")]
    WeakPassword,
    #[error("role must be 1-64 characters and contain no control characters")]
    InvalidRole,
    #[error("an account with that username already exists")]
    AlreadyExists,
    #[error(transparent)]
    Database(#[from] sqlx::Error),
    #[error(transparent)]
    Json(#[from] serde_json::Error),
    #[error("password hashing error: {0}")]
    PasswordHash(String),
}

impl From<argon2::password_hash::Error> for AccountError {
    fn from(error: argon2::password_hash::Error) -> Self {
        Self::PasswordHash(error.to_string())
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct Account {
    pub id: i64,
    pub username: String,
    pub roles: Vec<String>,
}

#[derive(Clone)]
pub struct Accounts {
    database: Database,
}

impl Accounts {
    pub async fn new(database: Database) -> Result<Self, AccountError> {
        let id_type = match database.kind() {
            DatabaseKind::Sqlite => "INTEGER PRIMARY KEY AUTOINCREMENT",
            DatabaseKind::Postgres => "BIGSERIAL PRIMARY KEY",
        };
        let statement = format!(
            "CREATE TABLE IF NOT EXISTS nyx_accounts (
                id {id_type},
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                roles TEXT NOT NULL DEFAULT '[]'
            )"
        );
        database.execute(&statement, &[]).await?;
        Ok(Self { database })
    }

    pub async fn register(&self, username: &str, password: &str) -> Result<Account, AccountError> {
        let username = username.trim().to_ascii_lowercase();
        if !valid_username(&username) {
            return Err(AccountError::InvalidUsername);
        }
        if password.chars().count() < 8 {
            return Err(AccountError::WeakPassword);
        }
        let password_hash = hash_password(password)?;
        let row = self
            .database
            .fetch_optional(
                "INSERT INTO nyx_accounts (username, password_hash) VALUES (?, ?) RETURNING id, username, roles",
                &[Value::Text(username), Value::Text(password_hash)],
            )
            .await
            .map_err(|error| {
                if matches!(&error, sqlx::Error::Database(database_error) if database_error.is_unique_violation())
                {
                    AccountError::AlreadyExists
                } else {
                    AccountError::Database(error)
                }
            })?
            .ok_or_else(|| {
                AccountError::Database(sqlx::Error::Protocol(
                    "account insert returned no row".to_string(),
                ))
            })?;
        account_from_row(&row)
    }

    pub async fn get(&self, account_id: i64) -> Result<Option<Account>, AccountError> {
        let row = self
            .database
            .fetch_optional(
                "SELECT id, username, roles FROM nyx_accounts WHERE id = ?",
                &[Value::Integer(account_id)],
            )
            .await?;
        row.as_ref().map(account_from_row).transpose()
    }

    pub async fn set_password(
        &self,
        account_id: i64,
        password: &str,
    ) -> Result<bool, AccountError> {
        if password.chars().count() < 8 {
            return Err(AccountError::WeakPassword);
        }
        let password_hash = hash_password(password)?;
        Ok(self
            .database
            .execute(
                "UPDATE nyx_accounts SET password_hash = ? WHERE id = ?",
                &[Value::Text(password_hash), Value::Integer(account_id)],
            )
            .await?
            > 0)
    }

    pub async fn set_role(
        &self,
        account_id: i64,
        role: &str,
    ) -> Result<Option<Account>, AccountError> {
        let role = role.trim();
        if role.is_empty() || role.len() > 64 || role.chars().any(char::is_control) {
            return Err(AccountError::InvalidRole);
        }
        self.set_roles(account_id, &[role.to_string()]).await
    }

    pub async fn authenticate(
        &self,
        username: &str,
        password: &str,
    ) -> Result<Option<Account>, AccountError> {
        let row = self
            .database
            .fetch_optional(
                "SELECT id, username, password_hash, roles FROM nyx_accounts WHERE username = ?",
                &[Value::Text(username.trim().to_ascii_lowercase())],
            )
            .await?;
        let Some(row) = row else {
            return Ok(None);
        };
        let encoded = database::text(&row, "password_hash")?;
        let parsed = PasswordHash::new(&encoded)?;
        if Argon2::default()
            .verify_password(password.as_bytes(), &parsed)
            .is_err()
        {
            return Ok(None);
        }
        account_from_row(&row).map(Some)
    }

    pub async fn set_roles(
        &self,
        account_id: i64,
        roles: &[String],
    ) -> Result<Option<Account>, AccountError> {
        let roles = serde_json::to_string(roles)?;
        let row = self
            .database
            .fetch_optional(
                "UPDATE nyx_accounts SET roles = ? WHERE id = ? RETURNING id, username, roles",
                &[Value::Text(roles), Value::Integer(account_id)],
            )
            .await?;
        row.as_ref().map(account_from_row).transpose()
    }
}

fn hash_password(password: &str) -> Result<String, AccountError> {
    let salt = SaltString::generate(&mut OsRng);
    Ok(Argon2::default()
        .hash_password(password.as_bytes(), &salt)?
        .to_string())
}

fn valid_username(username: &str) -> bool {
    let username = username.trim();
    (3..=32).contains(&username.len())
        && username.bytes().all(|byte| {
            byte.is_ascii_lowercase()
                || byte.is_ascii_uppercase()
                || byte.is_ascii_digit()
                || byte == b'_'
                || byte == b'-'
        })
}

fn account_from_row(row: &sqlx::any::AnyRow) -> Result<Account, AccountError> {
    let roles = serde_json::from_str(&database::text(row, "roles")?)?;
    Ok(Account {
        id: database::integer(row, "id")?,
        username: database::text(row, "username")?,
        roles,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn accounts_hash_passwords_and_manage_roles() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let accounts = Accounts::new(database).await.unwrap();
        let account = accounts
            .register("Ada", "correct horse battery")
            .await
            .unwrap();
        assert_eq!(account.username, "ada");
        assert!(accounts
            .authenticate("ada", "wrong password")
            .await
            .unwrap()
            .is_none());
        let signed_in = accounts
            .authenticate("ADA", "correct horse battery")
            .await
            .unwrap()
            .unwrap();
        let admin = accounts
            .set_role(signed_in.id, "admin")
            .await
            .unwrap()
            .unwrap();
        assert_eq!(admin.roles, ["admin"]);
        assert_eq!(accounts.get(admin.id).await.unwrap(), Some(admin.clone()));
        assert!(accounts
            .set_password(admin.id, "a new correct password")
            .await
            .unwrap());
        assert!(accounts
            .authenticate("ada", "correct horse battery")
            .await
            .unwrap()
            .is_none());
        assert!(accounts
            .authenticate("ada", "a new correct password")
            .await
            .unwrap()
            .is_some());
        assert!(matches!(
            accounts.set_role(admin.id, "\n").await,
            Err(AccountError::InvalidRole)
        ));
        assert!(matches!(
            accounts.register("ada", "another correct password").await,
            Err(AccountError::AlreadyExists)
        ));
    }
}
