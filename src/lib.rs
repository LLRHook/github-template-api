//! Batch repository processing behind a small, allocator-safe C ABI.
//!
//! No network, credentials, cache, or mutable global state belongs in this crate.

use serde_json::{Map, Value, json};
use std::collections::BTreeSet;
use std::ffi::{CString, c_char};

const INVALID_RESPONSE: &str = "Invalid response from GitHub";
type Result<T> = std::result::Result<T, &'static str>;

fn object(value: &Value) -> Result<&Map<String, Value>> {
    value.as_object().ok_or(INVALID_RESPONSE)
}

fn field<'a>(value: &'a Map<String, Value>, key: &str) -> Result<&'a Value> {
    value.get(key).ok_or(INVALID_RESPONSE)
}

fn text(value: &Value) -> Result<&str> {
    value.as_str().ok_or(INVALID_RESPONSE)
}

fn count(value: &Value) -> Result<u64> {
    value.as_u64().ok_or(INVALID_RESPONSE)
}

fn nullable_text(value: &Value) -> Result<Value> {
    if value.is_null() || value.is_string() {
        Ok(value.clone())
    } else {
        Err(INVALID_RESPONSE)
    }
}

fn topics(value: &Value) -> Result<&Vec<Value>> {
    let values = value.as_array().ok_or(INVALID_RESPONSE)?;
    if values.iter().all(Value::is_string) {
        Ok(values)
    } else {
        Err(INVALID_RESPONSE)
    }
}

// Python str.strip also treats the four ASCII information separators as whitespace.
fn language_key(value: &str) -> String {
    value
        .trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
        .to_lowercase()
}

fn repositories(request: &Map<String, Value>) -> Result<Value> {
    let repos = field(request, "repositories")?
        .as_array()
        .ok_or(INVALID_RESPONSE)?;
    let filter_forks = field(request, "filter_forks")?
        .as_bool()
        .ok_or(INVALID_RESPONSE)?;
    let languages: BTreeSet<String> = field(request, "languages")?
        .as_array()
        .ok_or(INVALID_RESPONSE)?
        .iter()
        .map(|value| text(value).map(language_key))
        .collect::<Result<BTreeSet<_>>>()?
        .into_iter()
        .filter(|value| !value.is_empty())
        .collect();
    let mut normalized = Vec::new();
    for value in repos {
        let repo = object(value)?;
        let fork = repo.get("fork").unwrap_or(&Value::Bool(false));
        if filter_forks && fork.as_bool().ok_or(INVALID_RESPONSE)? {
            continue;
        }
        let language = nullable_text(repo.get("language").unwrap_or(&Value::Null))?;
        // Match the original language comparison: do not trim the upstream language.
        if !languages.is_empty()
            && !languages.contains(&language.as_str().unwrap_or("").to_lowercase())
        {
            continue;
        }
        let mut result = Map::new();
        for (source, target) in [
            ("name", "name"),
            ("full_name", "full_name"),
            ("html_url", "url"),
            ("clone_url", "clone_url"),
        ] {
            result.insert(target.into(), json!(text(field(repo, source)?)?));
        }
        for key in ["created_at", "updated_at"] {
            result.insert(key.into(), nullable_text(field(repo, key)?)?);
        }
        for (source, target) in [
            ("id", "id"),
            ("stargazers_count", "stars"),
            ("forks_count", "forks"),
        ] {
            result.insert(target.into(), json!(count(field(repo, source)?)?));
        }
        result.insert("language".into(), language);
        result.insert(
            "description".into(),
            nullable_text(repo.get("description").unwrap_or(&json!("")))?,
        );
        for key in ["homepage", "pushed_at"] {
            let value = if key == "pushed_at" {
                field(repo, key)?
            } else {
                repo.get(key).unwrap_or(&Value::Null)
            };
            result.insert(key.into(), nullable_text(value)?);
        }
        result.insert(
            "topics".into(),
            json!(topics(repo.get("topics").unwrap_or(&json!([])))?),
        );
        result.insert(
            "is_private".into(),
            json!(field(repo, "private")?.as_bool().ok_or(INVALID_RESPONSE)?),
        );
        result.insert(
            "archived".into(),
            json!(
                repo.get("archived")
                    .unwrap_or(&Value::Bool(false))
                    .as_bool()
                    .ok_or(INVALID_RESPONSE)?
            ),
        );
        normalized.push(Value::Object(result));
    }
    // GitHub orders REST pages using the validated sort/direction query. Keep that
    // order (including ties) across all pages, rather than sorting each page locally.
    Ok(Value::Array(normalized))
}

fn featured(request: &Map<String, Value>) -> Result<Value> {
    let mut repos = field(request, "repositories")?
        .as_array()
        .ok_or(INVALID_RESPONSE)?
        .iter()
        .map(object)
        .collect::<Result<Vec<_>>>()?;
    let limit = count(field(request, "limit")?)?;
    // Validate before comparing, so malformed data cannot panic across the FFI.
    for repo in &repos {
        count(field(repo, "stars")?)?;
        for key in ["name", "url"] {
            text(field(repo, key)?)?;
        }
        nullable_text(field(repo, "updated_at")?)?;
        nullable_text(field(repo, "description")?)?;
        nullable_text(field(repo, "language")?)?;
        topics(field(repo, "topics")?)?;
    }
    // Stable descending sort matches Python sorted(..., reverse=True), including
    // equal star/date ties, without converting integers to lossy floating point.
    repos.sort_by(|left, right| {
        right["stars"]
            .as_u64()
            .cmp(&left["stars"].as_u64())
            .then_with(|| {
                right["updated_at"]
                    .as_str()
                    .cmp(&left["updated_at"].as_str())
            })
    });
    Ok(Value::Array(
        repos
            .into_iter()
            .take(usize::try_from(limit).unwrap_or(usize::MAX))
            .map(|repo| {
                let description = match repo["description"].as_str() {
                    Some(value) if !value.is_empty() => value,
                    _ => "No description available",
                };
                json!({
                    "name": repo["name"],
                    "description": description,
                    "url": repo["url"],
                    "language": repo["language"],
                    "stars": repo["stars"],
                    "topics": repo["topics"].as_array().unwrap().iter().take(5).collect::<Vec<_>>(),
                    "last_updated": repo["updated_at"],
                })
            })
            .collect(),
    ))
}

fn process(input: &[u8]) -> Value {
    let result = (|| {
        let request: Value = serde_json::from_slice(input).map_err(|_| INVALID_RESPONSE)?;
        let request = object(&request)?;
        match text(field(request, "operation")?)? {
            "repositories" => repositories(request),
            "featured" => featured(request),
            _ => Err(INVALID_RESPONSE),
        }
    })();
    match result {
        Ok(data) => json!({"data": data}),
        Err(message) => json!({"error": message}),
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn repository_processor_abi_version() -> u32 {
    1
}

/// Process one complete repository batch. The returned JSON string is owned by
/// Rust and must be released exactly once with `repository_processor_free`.
///
/// # Safety
/// A non-null input must point to `length` readable bytes, remain valid for this
/// call, and have length no greater than `isize::MAX`. Input is never retained.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn repository_processor_process(
    input: *const u8,
    length: usize,
) -> *mut c_char {
    let result = std::panic::catch_unwind(|| {
        if input.is_null() || length > isize::MAX as usize {
            json!({"error": INVALID_RESPONSE})
        } else {
            // SAFETY: the caller guarantees this borrowed buffer's lifetime/size.
            process(unsafe { std::slice::from_raw_parts(input, length) })
        }
    })
    .unwrap_or_else(|_| json!({"error": INVALID_RESPONSE}));
    // Serialized JSON escapes embedded NUL characters, so it is a valid CString.
    CString::new(result.to_string()).unwrap().into_raw()
}

/// Release a response, without exposing Rust allocation details to the caller.
///
/// # Safety
/// `response` must be null or an unmodified, live pointer returned by this library's
/// `repository_processor_process`. It must not be freed more than once.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn repository_processor_free(response: *mut c_char) {
    if !response.is_null() {
        // SAFETY: ownership is transferred back from the caller exactly once.
        drop(unsafe { CString::from_raw(response) });
    }
}

#[cfg(test)]
mod tests;
