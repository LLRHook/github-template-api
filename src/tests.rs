use super::*;
use std::ffi::CStr;

fn repo(name: &str) -> Value {
    json!({
        "id": 9007199254740993_u64, "name": name,
        "full_name": format!("octocat/{name}"), "description": null,
        "html_url": format!("https://example.com/{name}"),
        "clone_url": format!("https://example.com/{name}.git"),
        "language": "Python", "fork": false, "stargazers_count": 2,
        "forks_count": 0, "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-10-01T00:00:00Z", "pushed_at": null,
        "private": false,
    })
}

fn request(repositories: Value) -> Value {
    json!({
        "operation": "repositories", "repositories": repositories,
        "filter_forks": true, "languages": [],
    })
}

fn execute(value: Value) -> Value {
    process(value.to_string().as_bytes())
}

fn normalize(repos: Value) -> Value {
    execute(request(repos))["data"].clone()
}

#[test]
fn normalization_preserves_schema_defaults_nulls_and_integer_precision() {
    let result = normalize(json!([repo("世界")]))[0].clone();
    assert_eq!(
        result,
        json!({
            "id": 9007199254740993_u64, "name": "世界", "full_name": "octocat/世界",
            "description": null, "url": "https://example.com/世界",
            "clone_url": "https://example.com/世界.git", "language": "Python",
            "stars": 2, "forks": 0, "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-10-01T00:00:00Z", "pushed_at": null,
            "topics": [], "is_private": false, "homepage": null, "archived": false,
        })
    );
}

#[test]
fn missing_description_is_distinct_from_explicit_null() {
    let mut input = repo("default");
    input.as_object_mut().unwrap().remove("description");
    assert_eq!(normalize(json!([input]))[0]["description"], "");
    assert!(normalize(json!([repo("null")]))[0]["description"].is_null());
}

#[test]
fn nullable_dates_survive_normalization_and_stable_featured_projection() {
    for key in ["created_at", "updated_at", "pushed_at"] {
        let mut first = repo("first");
        let mut second = repo("second");
        first[key] = Value::Null;
        second[key] = Value::Null;
        let normalized = normalize(json!([first, second]));
        assert!(normalized[0][key].is_null());
        let result = execute(json!({
            "operation": "featured", "repositories": normalized, "limit": 2,
        }));
        assert_eq!(result["data"][0]["name"], "first");
        assert_eq!(result["data"][1]["name"], "second");
        if key == "updated_at" {
            assert!(result["data"][0]["last_updated"].is_null());
        }
    }
}

#[test]
fn language_filters_ignore_case_whitespace_duplicates_and_empty_entries() {
    let mut null_language = repo("none");
    null_language["language"] = Value::Null;
    let mut input = request(json!([null_language, repo("python")]));
    input["languages"] = json!(["  PYTHON ", "python", "", "\u{1c}\u{1f}"]);
    let result = execute(input);
    assert_eq!(result["data"].as_array().unwrap().len(), 1);
    assert_eq!(result["data"][0]["name"], "python");
}

#[test]
fn fork_filter_runs_before_projection_and_can_be_disabled() {
    let mut forked = repo("forked");
    forked["fork"] = json!(true);
    assert_eq!(
        normalize(json!([forked.clone(), repo("owned")]))[0]["name"],
        "owned"
    );
    let mut input = request(json!([forked]));
    input["filter_forks"] = json!(false);
    assert_eq!(execute(input)["data"][0]["name"], "forked");
    assert_eq!(normalize(json!([{"fork": true}])), json!([]));
}

#[test]
fn rest_order_and_optional_project_fields_are_preserved() {
    let mut first = repo("first");
    first["topics"] = json!(["api", "世界"]);
    first["archived"] = json!(true);
    first["homepage"] = json!("https://example.com");
    first["private"] = json!(true);
    first["ignored"] = json!("not exposed");
    let result = normalize(json!([first, repo("second")]));
    assert_eq!(result[0]["name"], "first");
    assert_eq!(result[1]["name"], "second");
    assert_eq!(result[0]["topics"], json!(["api", "世界"]));
    assert_eq!(result[0]["archived"], true);
    assert_eq!(result[0]["is_private"], true);
    assert_eq!(result[0]["homepage"], "https://example.com");
    assert!(result[0].get("ignored").is_none());
}

#[test]
fn malformed_repository_rows_are_atomic_sanitized_errors() {
    let mut invalid = vec![Value::Null, json!([]), json!(42), json!({})];
    for (key, value) in [
        ("id", json!(-1)),
        ("name", json!([])),
        ("private", json!(1)),
        ("language", json!({})),
        ("description", json!({"private": "detail"})),
        ("topics", Value::Null),
        ("topics", json!([2])),
        ("pushed_at", json!(true)),
        ("created_at", json!(1)),
        ("updated_at", json!({})),
        ("archived", json!("true")),
        ("stargazers_count", json!(1.2)),
    ] {
        let mut malformed = repo("invalid");
        malformed[key] = value;
        invalid.push(malformed);
    }
    for malformed in invalid {
        let result = execute(request(json!([repo("valid"), malformed])));
        assert_eq!(result, json!({"error": INVALID_RESPONSE}));
    }
}

#[test]
fn featured_ranks_by_stars_then_activity_with_stable_ties() {
    let mut repos = normalize(json!([
        repo("first"),
        repo("newer"),
        repo("tied"),
        repo("star")
    ]));
    repos[1]["updated_at"] = json!("2026-11-01T00:00:00Z");
    repos[3]["stars"] = json!(3);
    let result = execute(json!({"operation": "featured", "repositories": repos, "limit": 4}));
    let names: Vec<_> = result["data"]
        .as_array()
        .unwrap()
        .iter()
        .map(|repo| repo["name"].as_str().unwrap())
        .collect();
    assert_eq!(names, ["star", "newer", "first", "tied"]);
}

#[test]
fn featured_caps_topics_and_uses_description_fallback() {
    let mut input = repo("topic");
    input["topics"] = json!(["a", "b", "c", "d", "e", "f"]);
    let result = execute(json!({
        "operation": "featured", "repositories": normalize(json!([input])), "limit": 100,
    }));
    assert_eq!(
        result["data"][0],
        json!({
            "name": "topic", "description": "No description available",
            "url": "https://example.com/topic", "language": "Python", "stars": 2,
            "topics": ["a", "b", "c", "d", "e"], "last_updated": "2026-10-01T00:00:00Z",
        })
    );
}

#[test]
fn featured_validates_data_before_sorting_or_limiting() {
    let mut repos = normalize(json!([repo("bad")]));
    repos[0]["stars"] = json!("secret detail");
    let result = execute(json!({"operation": "featured", "repositories": repos, "limit": 0}));
    assert_eq!(result, json!({"error": INVALID_RESPONSE}));
}

#[test]
fn empty_batches_and_limits_are_valid() {
    assert_eq!(normalize(json!([])), json!([]));
    for limit in [0, u64::MAX] {
        let result = execute(json!({"operation": "featured", "repositories": [], "limit": limit}));
        assert_eq!(result, json!({"data": []}));
    }
}

#[test]
fn invalid_json_and_protocol_shapes_do_not_echo_input() {
    for input in [
        b"not-json secret".as_slice(),
        b"null",
        b"[]",
        b"{}",
        b"{\"operation\":\"unknown\"}",
        b"\xff",
    ] {
        assert_eq!(process(input), json!({"error": INVALID_RESPONSE}));
    }
    for (key, value) in [
        ("languages", json!("Python")),
        ("filter_forks", json!(0)),
        ("repositories", json!({})),
    ] {
        let mut input = request(json!([]));
        input[key] = value;
        assert_eq!(execute(input), json!({"error": INVALID_RESPONSE}));
    }
}

#[test]
fn ffi_round_trips_unicode_and_embedded_nul_with_rust_owned_allocation() {
    let mut repository = repo("世界\0\"\\");
    repository["id"] = json!(u64::MAX);
    let input = request(json!([repository])).to_string();
    unsafe {
        let output = repository_processor_process(input.as_ptr(), input.len());
        assert!(!output.is_null());
        let result: Value = serde_json::from_slice(CStr::from_ptr(output).to_bytes()).unwrap();
        repository_processor_free(output);
        assert_eq!(result["data"][0]["name"], "世界\0\"\\");
        assert_eq!(result["data"][0]["id"], json!(u64::MAX));
    }
}

#[test]
fn ffi_null_inputs_are_errors_and_null_release_is_safe() {
    assert_eq!(repository_processor_abi_version(), 1);
    unsafe {
        let output = repository_processor_process(std::ptr::null(), 0);
        assert_eq!(
            CStr::from_ptr(output).to_str().unwrap(),
            r#"{"error":"Invalid response from GitHub"}"#
        );
        repository_processor_free(output);
        repository_processor_free(std::ptr::null_mut());
    }
}
