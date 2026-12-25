use axum::extract::multipart::{Field, MultipartError};
use std::{
    io,
    path::{Path, PathBuf},
};
use thiserror::Error;
use tokio::{fs, io::AsyncWriteExt};
use uuid::Uuid;

#[derive(Debug, Error)]
pub enum UploadError {
    #[error("upload size limit must be greater than zero")]
    InvalidLimit,
    #[error("uploaded file has no safe filename")]
    InvalidFilename,
    #[error("uploaded file is empty")]
    EmptyFile,
    #[error("uploaded file exceeds the {limit}-byte limit")]
    TooLarge { limit: u64 },
    #[error("failed to remove partial upload: {0}")]
    Cleanup(io::Error),
    #[error(transparent)]
    Multipart(#[from] MultipartError),
    #[error(transparent)]
    Io(#[from] io::Error),
}

#[derive(Debug)]
pub struct StoredUpload {
    pub path: PathBuf,
    pub safe_name: String,
    pub content_type: Option<String>,
    pub size: u64,
}

pub async fn store_field(
    mut field: Field<'_>,
    directory: impl AsRef<Path>,
    max_bytes: u64,
) -> Result<StoredUpload, UploadError> {
    if max_bytes == 0 {
        return Err(UploadError::InvalidLimit);
    }
    let safe_name = field
        .file_name()
        .and_then(sanitize_name)
        .ok_or(UploadError::InvalidFilename)?;
    let content_type = field.content_type().map(str::to_string);
    let extension = Path::new(&safe_name)
        .extension()
        .and_then(|extension| extension.to_str())
        .filter(|extension| {
            !extension.is_empty()
                && extension.len() <= 12
                && extension.bytes().all(|byte| byte.is_ascii_alphanumeric())
        })
        .map(str::to_ascii_lowercase);
    let mut stored_name = Uuid::new_v4().simple().to_string();
    if let Some(extension) = extension {
        stored_name.push('.');
        stored_name.push_str(&extension);
    }

    fs::create_dir_all(directory.as_ref()).await?;
    let path = directory.as_ref().join(stored_name);
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&path)
        .await?;
    let result = async {
        let mut size = 0u64;
        while let Some(chunk) = field.chunk().await? {
            size = size
                .checked_add(chunk.len() as u64)
                .ok_or(UploadError::TooLarge { limit: max_bytes })?;
            if size > max_bytes {
                return Err(UploadError::TooLarge { limit: max_bytes });
            }
            file.write_all(&chunk).await?;
        }
        if size == 0 {
            return Err(UploadError::EmptyFile);
        }
        file.flush().await?;
        Ok(size)
    }
    .await;
    let size = match result {
        Ok(size) => size,
        Err(error) => {
            drop(file);
            if let Err(cleanup_error) = fs::remove_file(&path).await {
                if cleanup_error.kind() != io::ErrorKind::NotFound {
                    return Err(UploadError::Cleanup(cleanup_error));
                }
            }
            return Err(error);
        }
    };
    Ok(StoredUpload {
        path,
        safe_name,
        content_type,
        size,
    })
}

fn sanitize_name(filename: &str) -> Option<String> {
    let basename = filename.replace('\\', "/");
    let basename = basename.rsplit('/').next()?.trim();
    let safe = basename
        .chars()
        .filter(|character| {
            character.is_ascii_alphanumeric() || matches!(character, '.' | '_' | '-' | ' ')
        })
        .take(128)
        .collect::<String>();
    (!safe.is_empty() && safe != "." && safe != "..").then_some(safe)
}
