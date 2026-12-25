use serde::Serialize;
use sqlx::{
    any::{AnyArguments, AnyPoolOptions, AnyRow},
    Any, AnyPool, Row, Transaction,
};
use std::{
    collections::{HashMap, HashSet},
    io,
    path::Path,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Once, RwLock,
    },
    time::{Duration, Instant},
};

static INSTALL_DRIVERS: Once = Once::new();

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum DatabaseKind {
    Sqlite,
    Postgres,
}

fn ensure_unique_column_names(table: &str, names: &[&str]) -> Result<(), SchemaError> {
    let mut seen = HashSet::with_capacity(names.len());
    for name in names {
        if !seen.insert(*name) {
            return Err(SchemaError::InvalidDefinition {
                table: table.to_string(),
                reason: format!("duplicate column {name:?}"),
            });
        }
    }
    Ok(())
}

#[derive(Clone, Debug, PartialEq)]
pub enum Value {
    Null,
    Integer(i64),
    Real(f64),
    Text(String),
    Blob(Vec<u8>),
    Boolean(bool),
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum ColumnType {
    Text,
    ShortText { max_length: u16 },
    WholeNumber,
    BigNumber,
    Decimal,
    Boolean,
    Timestamp,
}

#[derive(Clone, Debug)]
pub struct ColumnDefinition {
    pub name: String,
    pub column_type: ColumnType,
    pub required: bool,
    pub unique: bool,
    pub default: Option<Value>,
}

impl ColumnDefinition {
    pub fn new(name: impl Into<String>, column_type: ColumnType) -> Self {
        Self {
            name: name.into(),
            column_type,
            required: false,
            unique: false,
            default: None,
        }
    }

    pub fn required(mut self) -> Self {
        self.required = true;
        self
    }

    pub fn unique(mut self) -> Self {
        self.unique = true;
        self
    }

    pub fn default(mut self, value: Value) -> Self {
        self.default = Some(value);
        self
    }
}

#[derive(Clone, Debug)]
pub struct IndexDefinition {
    pub columns: Vec<String>,
    pub unique: bool,
}

impl IndexDefinition {
    pub fn new(columns: impl IntoIterator<Item = impl Into<String>>) -> Self {
        Self {
            columns: columns.into_iter().map(Into::into).collect(),
            unique: false,
        }
    }

    pub fn unique(mut self) -> Self {
        self.unique = true;
        self
    }
}

#[derive(Clone, Debug)]
pub struct TableDefinition {
    pub name: String,
    pub columns: Vec<ColumnDefinition>,
    pub indexes: Vec<IndexDefinition>,
}

impl TableDefinition {
    pub fn new(name: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            columns: Vec::new(),
            indexes: Vec::new(),
        }
    }

    pub fn column(mut self, column: ColumnDefinition) -> Self {
        self.columns.push(column);
        self
    }

    pub fn index(mut self, index: IndexDefinition) -> Self {
        self.indexes.push(index);
        self
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum SortDirection {
    Ascending,
    Descending,
}

#[derive(Debug, thiserror::Error)]
pub enum SchemaError {
    #[error("invalid SQL identifier {0:?}")]
    InvalidIdentifier(String),
    #[error("table {table} has no column {column:?}")]
    UnknownColumn { table: String, column: String },
    #[error("table {table} has an invalid schema: {reason}")]
    InvalidDefinition { table: String, reason: String },
    #[error("insert into {0} returned no id")]
    MissingReturnedId(String),
    #[error("count query on {0} returned no row")]
    MissingCount(String),
    #[error(transparent)]
    Database(#[from] sqlx::Error),
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct DatabaseMetricsSnapshot {
    pub kind: String,
    pub queries_total: u64,
    pub query_errors: u64,
    pub slow_queries: u64,
    pub average_query_ms: f64,
    pub reachable: Option<bool>,
    pub ping_ms: Option<f64>,
}

#[derive(Default)]
struct DatabaseMetrics {
    queries: AtomicU64,
    errors: AtomicU64,
    slow_queries: AtomicU64,
    total_nanos: AtomicU64,
}

impl DatabaseMetrics {
    fn record(&self, elapsed: Duration, failed: bool) {
        self.queries.fetch_add(1, Ordering::Relaxed);
        if failed {
            self.errors.fetch_add(1, Ordering::Relaxed);
        }
        if elapsed > Duration::from_millis(250) {
            self.slow_queries.fetch_add(1, Ordering::Relaxed);
        }
        self.total_nanos.fetch_add(
            elapsed.as_nanos().min(u64::MAX as u128) as u64,
            Ordering::Relaxed,
        );
    }

    fn snapshot(&self) -> DatabaseMetricsSnapshot {
        let queries_total = self.queries.load(Ordering::Relaxed);
        let total_nanos = self.total_nanos.load(Ordering::Relaxed);
        DatabaseMetricsSnapshot {
            kind: String::new(),
            queries_total,
            query_errors: self.errors.load(Ordering::Relaxed),
            slow_queries: self.slow_queries.load(Ordering::Relaxed),
            average_query_ms: if queries_total == 0 {
                0.0
            } else {
                total_nanos as f64 / queries_total as f64 / 1_000_000.0
            },
            reachable: None,
            ping_ms: None,
        }
    }
}

#[derive(Clone)]
pub struct Database {
    pool: AnyPool,
    kind: DatabaseKind,
    declared: Arc<RwLock<HashMap<String, HashSet<String>>>>,
    metrics: Arc<DatabaseMetrics>,
}

#[derive(Clone)]
pub struct Table {
    database: Database,
    name: String,
}

impl Database {
    pub async fn connect(
        postgres_url: Option<&str>,
        sqlite_file: impl AsRef<Path>,
        require_postgres: bool,
    ) -> Result<Self, sqlx::Error> {
        INSTALL_DRIVERS.call_once(sqlx::any::install_default_drivers);

        if let Some(url) = postgres_url.filter(|url| !url.is_empty()) {
            match AnyPoolOptions::new()
                .max_connections(16)
                .acquire_timeout(Duration::from_secs(5))
                .connect(url)
                .await
            {
                Ok(pool) => {
                    return Ok(Self {
                        pool,
                        kind: DatabaseKind::Postgres,
                        declared: Arc::default(),
                        metrics: Arc::default(),
                    });
                }
                Err(error) if require_postgres => return Err(error),
                Err(_) => {
                    eprintln!("PostgreSQL connection failed; falling back to SQLite");
                }
            }
        } else if require_postgres {
            return Err(sqlx::Error::Configuration(Box::new(io::Error::new(
                io::ErrorKind::InvalidInput,
                "PostgreSQL is required but no PostgreSQL URL was configured",
            ))));
        }

        let path = sqlite_file.as_ref();
        let url = sqlite_url(path);
        let max_connections = if path == Path::new(":memory:") { 1 } else { 8 };
        let pool = AnyPoolOptions::new()
            .max_connections(max_connections)
            .connect(&url)
            .await?;
        Ok(Self {
            pool,
            kind: DatabaseKind::Sqlite,
            declared: Arc::default(),
            metrics: Arc::default(),
        })
    }

    pub fn kind(&self) -> DatabaseKind {
        self.kind
    }

    pub fn pool(&self) -> &AnyPool {
        &self.pool
    }

    pub fn metrics_snapshot(&self) -> DatabaseMetricsSnapshot {
        let mut snapshot = self.metrics.snapshot();
        snapshot.kind = match self.kind {
            DatabaseKind::Sqlite => "sqlite",
            DatabaseKind::Postgres => "postgresql",
        }
        .to_string();
        snapshot
    }

    pub fn table(&self, name: impl Into<String>) -> Result<Table, SchemaError> {
        let name = name.into();
        validate_identifier(&name)?;
        Ok(Table {
            database: self.clone(),
            name,
        })
    }

    pub async fn ensure_schema(&self, definitions: &[TableDefinition]) -> Result<(), SchemaError> {
        let mut transaction = self.pool.begin().await?;
        if self.kind == DatabaseKind::Postgres {
            sqlx::query::<Any>("SELECT pg_advisory_xact_lock(7357001)")
                .execute(&mut *transaction)
                .await?;
        }
        let mut declared = Vec::with_capacity(definitions.len());
        for definition in definitions {
            let columns = validate_table_definition(definition)?;
            let primary_key = match self.kind {
                DatabaseKind::Sqlite => "INTEGER PRIMARY KEY AUTOINCREMENT",
                DatabaseKind::Postgres => "BIGSERIAL PRIMARY KEY",
            };
            let mut declarations = vec![format!("id {primary_key}")];
            declarations.extend(
                definition
                    .columns
                    .iter()
                    .map(|column| column_sql(column, true, self.kind, &definition.name))
                    .collect::<Result<Vec<_>, _>>()?,
            );
            execute_transaction(
                &mut transaction,
                &format!(
                    "CREATE TABLE IF NOT EXISTS {} ({})",
                    definition.name,
                    declarations.join(", ")
                ),
                &[],
            )
            .await?;

            let existing = match self.kind {
                DatabaseKind::Sqlite => fetch_all_transaction(
                    &mut transaction,
                    "SELECT name FROM pragma_table_info(?)",
                    &[Value::Text(definition.name.clone())],
                )
                .await?
                .iter()
                .map(|row| row.try_get::<String, _>("name"))
                .collect::<Result<HashSet<_>, _>>()?,
                DatabaseKind::Postgres => fetch_all_transaction(
                    &mut transaction,
                    "SELECT column_name FROM information_schema.columns \
                         WHERE table_name = ? AND table_schema = current_schema()",
                    &[Value::Text(definition.name.clone())],
                )
                .await?
                .iter()
                .map(|row| row.try_get::<String, _>("column_name"))
                .collect::<Result<HashSet<_>, _>>()?,
            };
            for column in &definition.columns {
                if !existing.contains(&column.name) {
                    execute_transaction(
                        &mut transaction,
                        &format!(
                            "ALTER TABLE {} ADD COLUMN {}",
                            definition.name,
                            column_sql(column, false, self.kind, &definition.name)?
                        ),
                        &[],
                    )
                    .await?;
                }
            }
            for index in &definition.indexes {
                let index_name = format!("{}_{}", definition.name, index.columns.join("_"));
                execute_transaction(
                    &mut transaction,
                    &format!(
                        "CREATE {}INDEX IF NOT EXISTS {} ON {} ({})",
                        if index.unique { "UNIQUE " } else { "" },
                        index_name,
                        definition.name,
                        index.columns.join(", ")
                    ),
                    &[],
                )
                .await?;
            }
            declared.push((definition.name.clone(), columns));
        }
        transaction.commit().await?;
        let mut known_tables = self
            .declared
            .write()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        for (name, columns) in declared {
            known_tables.insert(name, columns);
        }
        Ok(())
    }

    pub async fn execute(&self, statement: &str, values: &[Value]) -> Result<u64, sqlx::Error> {
        let started = Instant::now();
        let query = bind_values(sqlx::query::<Any>(statement), values);
        let result = query.execute(&self.pool).await;
        self.metrics.record(started.elapsed(), result.is_err());
        Ok(result?.rows_affected())
    }
}

impl Table {
    pub fn name(&self) -> &str {
        &self.name
    }

    pub async fn add(&self, columns: &[(&str, Value)]) -> Result<i64, SchemaError> {
        let names = columns.iter().map(|(name, _)| *name).collect::<Vec<_>>();
        self.validate_columns(&names)?;
        ensure_unique_column_names(&self.name, &names)?;
        let statement = if columns.is_empty() {
            format!("INSERT INTO {} DEFAULT VALUES RETURNING id", self.name)
        } else {
            format!(
                "INSERT INTO {} ({}) VALUES ({}) RETURNING id",
                self.name,
                names.join(", "),
                vec!["?"; columns.len()].join(", ")
            )
        };
        let values = columns
            .iter()
            .map(|(_, value)| value.clone())
            .collect::<Vec<_>>();
        self.database
            .fetch_optional(&statement, &values)
            .await?
            .ok_or_else(|| SchemaError::MissingReturnedId(self.name.clone()))?
            .try_get("id")
            .map_err(SchemaError::Database)
    }

    pub async fn find(
        &self,
        filters: &[(&str, Value)],
        order_by: &[(&str, SortDirection)],
        limit: Option<u64>,
        offset: Option<u64>,
    ) -> Result<Vec<AnyRow>, SchemaError> {
        let (where_sql, values) = self.where_clause(filters)?;
        self.validate_columns(
            &order_by
                .iter()
                .map(|(column, _)| *column)
                .collect::<Vec<_>>(),
        )?;
        let mut statement = format!("SELECT * FROM {}{}", self.name, where_sql);
        if !order_by.is_empty() {
            let order = order_by
                .iter()
                .map(|(column, direction)| {
                    format!(
                        "{} {}",
                        column,
                        match direction {
                            SortDirection::Ascending => "ASC",
                            SortDirection::Descending => "DESC",
                        }
                    )
                })
                .collect::<Vec<_>>()
                .join(", ");
            statement.push_str(" ORDER BY ");
            statement.push_str(&order);
        }
        if let Some(limit) = limit {
            statement.push_str(&format!(" LIMIT {limit}"));
        }
        if let Some(offset) = offset {
            if limit.is_none() {
                statement.push_str(match self.database.kind {
                    DatabaseKind::Sqlite => " LIMIT -1",
                    DatabaseKind::Postgres => " LIMIT ALL",
                });
            }
            statement.push_str(&format!(" OFFSET {offset}"));
        }
        let query = bind_values(sqlx::query::<Any>(&statement), &values).persistent(false);
        let started = Instant::now();
        let result = query.fetch_all(self.database.pool()).await;
        self.database
            .metrics
            .record(started.elapsed(), result.is_err());
        Ok(result?)
    }

    pub async fn find_one(
        &self,
        filters: &[(&str, Value)],
        order_by: &[(&str, SortDirection)],
    ) -> Result<Option<AnyRow>, SchemaError> {
        Ok(self
            .find(filters, order_by, Some(1), None)
            .await?
            .into_iter()
            .next())
    }

    pub async fn get(&self, id: i64) -> Result<Option<AnyRow>, SchemaError> {
        self.find_one(&[("id", Value::Integer(id))], &[]).await
    }

    pub async fn count(&self, filters: &[(&str, Value)]) -> Result<i64, SchemaError> {
        let (where_sql, values) = self.where_clause(filters)?;
        let row = self
            .database
            .fetch_optional(
                &format!("SELECT COUNT(*) AS count FROM {}{}", self.name, where_sql),
                &values,
            )
            .await?
            .ok_or_else(|| SchemaError::MissingCount(self.name.clone()))?;
        Ok(row.try_get("count")?)
    }

    pub async fn exists(&self, filters: &[(&str, Value)]) -> Result<bool, SchemaError> {
        let (where_sql, values) = self.where_clause(filters)?;
        Ok(self
            .database
            .fetch_optional(
                &format!("SELECT 1 FROM {}{} LIMIT 1", self.name, where_sql),
                &values,
            )
            .await?
            .is_some())
    }

    pub async fn update(&self, id: i64, columns: &[(&str, Value)]) -> Result<bool, SchemaError> {
        if columns.is_empty() {
            return Err(SchemaError::InvalidDefinition {
                table: self.name.clone(),
                reason: "update requires at least one column".to_string(),
            });
        }
        let names = columns.iter().map(|(name, _)| *name).collect::<Vec<_>>();
        self.validate_columns(&names)?;
        ensure_unique_column_names(&self.name, &names)?;
        let assignments = columns
            .iter()
            .map(|(name, _)| format!("{name} = ?"))
            .collect::<Vec<_>>()
            .join(", ");
        let mut values = columns
            .iter()
            .map(|(_, value)| value.clone())
            .collect::<Vec<_>>();
        values.push(Value::Integer(id));
        Ok(self
            .database
            .execute(
                &format!("UPDATE {} SET {assignments} WHERE id = ?", self.name),
                &values,
            )
            .await?
            > 0)
    }

    pub async fn remove(&self, id: i64) -> Result<bool, SchemaError> {
        Ok(self
            .database
            .execute(
                &format!("DELETE FROM {} WHERE id = ?", self.name),
                &[Value::Integer(id)],
            )
            .await?
            > 0)
    }

    fn where_clause(&self, filters: &[(&str, Value)]) -> Result<(String, Vec<Value>), SchemaError> {
        self.validate_columns(&filters.iter().map(|(name, _)| *name).collect::<Vec<_>>())?;
        let mut terms = Vec::with_capacity(filters.len());
        let mut values = Vec::with_capacity(filters.len());
        for (name, value) in filters {
            if matches!(value, Value::Null) {
                terms.push(format!("{name} IS NULL"));
            } else {
                terms.push(format!("{name} = ?"));
                values.push(value.clone());
            }
        }
        let clause = if terms.is_empty() {
            String::new()
        } else {
            format!(" WHERE {}", terms.join(" AND "))
        };
        Ok((clause, values))
    }

    fn validate_columns(&self, names: &[&str]) -> Result<(), SchemaError> {
        for name in names {
            validate_identifier(name)?;
        }
        let declared = self
            .database
            .declared
            .read()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if let Some(columns) = declared.get(&self.name) {
            for name in names {
                if !columns.contains(*name) {
                    return Err(SchemaError::UnknownColumn {
                        table: self.name.clone(),
                        column: (*name).to_string(),
                    });
                }
            }
        }
        Ok(())
    }
}

impl Database {
    pub async fn fetch_all(
        &self,
        statement: &str,
        values: &[Value],
    ) -> Result<Vec<AnyRow>, sqlx::Error> {
        let started = Instant::now();
        let query = bind_values(sqlx::query::<Any>(statement), values);
        let result = query.fetch_all(&self.pool).await;
        self.metrics.record(started.elapsed(), result.is_err());
        result
    }

    pub async fn fetch_optional(
        &self,
        statement: &str,
        values: &[Value],
    ) -> Result<Option<AnyRow>, sqlx::Error> {
        let started = Instant::now();
        let query = bind_values(sqlx::query::<Any>(statement), values);
        let result = query.fetch_optional(&self.pool).await;
        self.metrics.record(started.elapsed(), result.is_err());
        result
    }

    pub async fn begin(&self) -> Result<Transaction<'_, Any>, sqlx::Error> {
        self.pool.begin().await
    }
}

fn bind_values<'q>(
    mut query: sqlx::query::Query<'q, Any, AnyArguments<'q>>,
    values: &[Value],
) -> sqlx::query::Query<'q, Any, AnyArguments<'q>> {
    for value in values {
        query = match value {
            Value::Null => query.bind(Option::<String>::None),
            Value::Integer(value) => query.bind(*value),
            Value::Real(value) => query.bind(*value),
            Value::Text(value) => query.bind(value.clone()),
            Value::Blob(value) => query.bind(value.clone()),
            Value::Boolean(value) => query.bind(*value),
        };
    }
    query
}

fn validate_identifier(name: &str) -> Result<(), SchemaError> {
    let mut bytes = name.bytes();
    let valid_start = bytes
        .next()
        .is_some_and(|byte| byte.is_ascii_alphabetic() || byte == b'_');
    if !valid_start
        || bytes.any(|byte| !byte.is_ascii_alphanumeric() && byte != b'_')
        || name.len() > 63
    {
        return Err(SchemaError::InvalidIdentifier(name.to_string()));
    }
    Ok(())
}

fn validate_table_definition(definition: &TableDefinition) -> Result<HashSet<String>, SchemaError> {
    validate_identifier(&definition.name)?;
    let mut columns = HashSet::from(["id".to_string()]);
    for column in &definition.columns {
        validate_identifier(&column.name)?;
        if column.name == "id" || !columns.insert(column.name.clone()) {
            return Err(SchemaError::InvalidDefinition {
                table: definition.name.clone(),
                reason: format!("duplicate or reserved column {:?}", column.name),
            });
        }
        column_sql(column, true, DatabaseKind::Postgres, &definition.name)?;
    }
    for index in &definition.indexes {
        if index.columns.is_empty() {
            return Err(SchemaError::InvalidDefinition {
                table: definition.name.clone(),
                reason: "indexes must contain at least one column".to_string(),
            });
        }
        let mut indexed = HashSet::new();
        for column in &index.columns {
            validate_identifier(column)?;
            if !columns.contains(column) {
                return Err(SchemaError::UnknownColumn {
                    table: definition.name.clone(),
                    column: column.clone(),
                });
            }
            if !indexed.insert(column) {
                return Err(SchemaError::InvalidDefinition {
                    table: definition.name.clone(),
                    reason: format!("duplicate index column {column:?}"),
                });
            }
        }
        let index_name = format!("{}_{}", definition.name, index.columns.join("_"));
        validate_identifier(&index_name)?;
    }
    Ok(columns)
}

fn column_sql(
    column: &ColumnDefinition,
    creating_table: bool,
    database_kind: DatabaseKind,
    table: &str,
) -> Result<String, SchemaError> {
    let sql_type = match &column.column_type {
        ColumnType::Text => "TEXT".to_string(),
        ColumnType::ShortText { max_length } if *max_length > 0 => {
            format!("VARCHAR({max_length})")
        }
        ColumnType::ShortText { .. } => {
            return Err(SchemaError::InvalidDefinition {
                table: table.to_string(),
                reason: format!(
                    "short-text column {:?} requires a positive length",
                    column.name
                ),
            });
        }
        ColumnType::WholeNumber => "INTEGER".to_string(),
        ColumnType::BigNumber => "BIGINT".to_string(),
        ColumnType::Decimal | ColumnType::Timestamp => "DOUBLE PRECISION".to_string(),
        ColumnType::Boolean => match database_kind {
            DatabaseKind::Sqlite => "INTEGER".to_string(),
            DatabaseKind::Postgres => "BOOLEAN".to_string(),
        },
    };
    let mut sql = format!("{} {sql_type}", column.name);
    if let Some(default) = &column.default {
        sql.push_str(" DEFAULT ");
        sql.push_str(&default_sql(default, &column.column_type).ok_or_else(|| {
            SchemaError::InvalidDefinition {
                table: table.to_string(),
                reason: format!(
                    "default value does not match the type of column {:?}",
                    column.name
                ),
            }
        })?);
    }
    if column.required && (creating_table || column.default.is_some()) {
        sql.push_str(" NOT NULL");
    }
    if column.unique && creating_table {
        sql.push_str(" UNIQUE");
    }
    Ok(sql)
}

fn default_sql(value: &Value, column_type: &ColumnType) -> Option<String> {
    match (value, column_type) {
        (Value::Null, _) => None,
        (Value::Text(value), ColumnType::Text | ColumnType::ShortText { .. }) => {
            Some(format!("'{}'", value.replace('\'', "''")))
        }
        (Value::Integer(value), ColumnType::WholeNumber | ColumnType::BigNumber) => {
            Some(value.to_string())
        }
        (Value::Integer(value), ColumnType::Decimal | ColumnType::Timestamp) => {
            Some(value.to_string())
        }
        (Value::Real(value), ColumnType::Decimal | ColumnType::Timestamp) if value.is_finite() => {
            Some(value.to_string())
        }
        (Value::Boolean(value), ColumnType::Boolean) => Some(if *value {
            "TRUE".to_string()
        } else {
            "FALSE".to_string()
        }),
        _ => None,
    }
}

async fn execute_transaction(
    transaction: &mut Transaction<'_, Any>,
    statement: &str,
    values: &[Value],
) -> Result<u64, sqlx::Error> {
    let query = bind_values(sqlx::query::<Any>(statement), values);
    Ok(query.execute(&mut **transaction).await?.rows_affected())
}

async fn fetch_all_transaction(
    transaction: &mut Transaction<'_, Any>,
    statement: &str,
    values: &[Value],
) -> Result<Vec<AnyRow>, sqlx::Error> {
    let query = bind_values(sqlx::query::<Any>(statement), values);
    query.fetch_all(&mut **transaction).await
}

fn sqlite_url(path: &Path) -> String {
    if path == Path::new(":memory:") {
        return "sqlite::memory:".to_string();
    }
    let path = path.to_string_lossy().replace('\\', "/");
    let encoded = path
        .bytes()
        .map(|byte| match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'/' | b':' | b'.' | b'_' | b'-' | b'~' => {
                (byte as char).to_string()
            }
            _ => format!("%{byte:02X}"),
        })
        .collect::<String>();
    format!("sqlite://{encoded}?mode=rwc")
}

pub fn text(row: &AnyRow, column: &str) -> Result<String, sqlx::Error> {
    row.try_get(column)
}

pub fn integer(row: &AnyRow, column: &str) -> Result<i64, sqlx::Error> {
    row.try_get(column)
}

pub fn real(row: &AnyRow, column: &str) -> Result<f64, sqlx::Error> {
    row.try_get(column)
}

pub fn blob(row: &AnyRow, column: &str) -> Result<Vec<u8>, sqlx::Error> {
    row.try_get(column)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn sqlite_queries_bind_values_and_decode_rows() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        assert_eq!(database.kind(), DatabaseKind::Sqlite);
        database
            .execute(
                "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)",
                &[],
            )
            .await
            .unwrap();
        database
            .execute(
                "INSERT INTO notes (body) VALUES (?)",
                &[Value::Text("safe <note>".to_string())],
            )
            .await
            .unwrap();

        let row = database
            .fetch_optional(
                "SELECT id, body FROM notes WHERE id = ?",
                &[Value::Integer(1)],
            )
            .await
            .unwrap()
            .unwrap();
        assert_eq!(integer(&row, "id").unwrap(), 1);
        assert_eq!(text(&row, "body").unwrap(), "safe <note>");
        assert!(database
            .fetch_optional("SELECT id FROM notes WHERE id = ?", &[Value::Integer(2)])
            .await
            .unwrap()
            .is_none());
    }

    #[tokio::test]
    async fn database_metrics_count_queries_errors_and_latency() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        database
            .execute("CREATE TABLE metric_test (id INTEGER)", &[])
            .await
            .unwrap();
        database
            .fetch_all("SELECT id FROM metric_test", &[])
            .await
            .unwrap();
        assert!(database
            .fetch_optional("SELECT missing FROM metric_test", &[])
            .await
            .is_err());
        let metrics = database.metrics_snapshot();
        assert_eq!(metrics.kind, "sqlite");
        assert_eq!(metrics.queries_total, 3);
        assert_eq!(metrics.query_errors, 1);
        assert_eq!(metrics.slow_queries, 0);
        assert!(metrics.average_query_ms >= 0.0);
        assert_eq!(metrics.reachable, None);
    }

    #[tokio::test]
    async fn managed_schema_migrates_additive_columns_and_table_api_is_parameterized() {
        let database = Database::connect(None, ":memory:", false).await.unwrap();
        let base_schema = TableDefinition::new("notes")
            .column(
                ColumnDefinition::new("title", ColumnType::ShortText { max_length: 80 }).required(),
            )
            .column(
                ColumnDefinition::new("stars", ColumnType::WholeNumber).default(Value::Integer(0)),
            )
            .index(IndexDefinition::new(["stars"]));
        database
            .ensure_schema(std::slice::from_ref(&base_schema))
            .await
            .unwrap();

        let notes = database.table("notes").unwrap();
        let unsafe_text = "alpha'; DROP TABLE notes; --";
        let first = notes
            .add(&[("title", Value::Text(unsafe_text.to_string()))])
            .await
            .unwrap();
        let second = notes
            .add(&[
                ("title", Value::Text("beta".to_string())),
                ("stars", Value::Integer(3)),
            ])
            .await
            .unwrap();
        let first_row = notes.get(first).await.unwrap().unwrap();
        assert_eq!(text(&first_row, "title").unwrap(), unsafe_text);
        assert_eq!(integer(&first_row, "stars").unwrap(), 0);
        assert_eq!(notes.count(&[]).await.unwrap(), 2);
        assert!(notes
            .exists(&[("title", Value::Text("beta".to_string()))])
            .await
            .unwrap());
        let filtered = notes
            .find(
                &[("title", Value::Text("beta".to_string()))],
                &[],
                None,
                None,
            )
            .await
            .unwrap();
        assert_eq!(filtered.len(), 1);
        assert_eq!(integer(&filtered[0], "stars").unwrap(), 3);
        assert_eq!(
            text(
                &notes
                    .find(&[], &[("stars", SortDirection::Descending)], Some(1), None)
                    .await
                    .unwrap()[0],
                "title"
            )
            .unwrap(),
            "beta"
        );
        assert_eq!(notes.find(&[], &[], None, Some(1)).await.unwrap().len(), 1);
        assert!(notes
            .update(first, &[("stars", Value::Integer(5))])
            .await
            .unwrap());
        assert_eq!(
            integer(&notes.get(first).await.unwrap().unwrap(), "stars").unwrap(),
            5
        );
        assert!(matches!(
            notes
                .add(&[("title; DROP TABLE notes", Value::Text("x".into()))])
                .await,
            Err(SchemaError::InvalidIdentifier(_))
        ));
        assert!(matches!(
            notes.add(&[("missing", Value::Integer(1))]).await,
            Err(SchemaError::UnknownColumn { .. })
        ));
        assert!(matches!(
            notes
                .add(&[
                    ("title", Value::Text("duplicate".into())),
                    ("title", Value::Text("column".into()))
                ])
                .await,
            Err(SchemaError::InvalidDefinition { .. })
        ));

        let migrated_schema = base_schema
            .column(
                ColumnDefinition::new("done", ColumnType::Boolean).default(Value::Boolean(false)),
            )
            .column(ColumnDefinition::new("due", ColumnType::Timestamp).required());
        database.ensure_schema(&[migrated_schema]).await.unwrap();
        let migrated = notes.get(first).await.unwrap().unwrap();
        assert_eq!(integer(&migrated, "done").unwrap(), 0);
        assert_eq!(migrated.try_get::<Option<f64>, _>("due").unwrap(), None);
        let bool_id = notes
            .add(&[
                ("title", Value::Text("boolean binding".into())),
                ("done", Value::Boolean(true)),
            ])
            .await
            .unwrap();
        assert_eq!(
            integer(&notes.get(bool_id).await.unwrap().unwrap(), "done").unwrap(),
            1
        );
        assert!(notes.remove(second).await.unwrap());
        assert!(!notes.remove(second).await.unwrap());
        assert_eq!(notes.count(&[]).await.unwrap(), 2);
    }

    #[tokio::test]
    async fn failed_postgres_connection_falls_back_only_when_optional() {
        let database = Database::connect(
            Some("postgres://nobody@127.0.0.1:1/none"),
            ":memory:",
            false,
        )
        .await
        .unwrap();
        assert_eq!(database.kind(), DatabaseKind::Sqlite);

        assert!(Database::connect(None, ":memory:", true).await.is_err());
    }
}
