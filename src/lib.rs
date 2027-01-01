use chrono::{DateTime, NaiveDate, Offset, TimeDelta, Utc};
use http::{Method, StatusCode};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{cell::Cell, collections::BTreeSet};
use url::Url;
use wormation_plugin_sdk::guest_v3::{self as api, *};

struct GoogleCalendar;
const KIND: &str = "calendar.events";
const BASE: &str = "https://www.googleapis.com/calendar/v3/calendars";
const MAX_REPLY_BYTES: usize = 512 * 1024;
const MAX_OUTPUT_BYTES: usize = 2 * 1024 * 1024;
const PAGE_SIZE: usize = 100;
const MAX_PAGES: usize = 10;
const EVENT_FIELDS: &str =
    "id,iCalUID,summary,status,description,location,start,end,htmlLink,recurringEventId,etag";

#[derive(Clone, Copy, Default, PartialEq, Deserialize)]
#[serde(rename_all = "camelCase")]
enum Operation {
    #[default]
    List,
    Create,
    Update,
    Delete,
}

#[derive(Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
struct Config {
    operation: Operation,
    calendar_id: String,
    time_min: String,
    time_max: String,
    page_token: String,
    max_pages: Option<usize>,
    combine_events: bool,
    event_id: String,
    confirm_delete: bool,
    summary: Option<String>,
    description: Option<String>,
    location: Option<String>,
    start: String,
    end: String,
    time_zone: String,
}

fn valid_id(id: &str, max_bytes: usize) -> bool {
    !id.is_empty()
        && id.len() <= max_bytes
        && !matches!(id, "." | "..")
        && id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"@._+-#".contains(&byte))
}

impl Config {
    fn parse(value: &str) -> Result<Self, String> {
        let cfg: Self =
            serde_json::from_str(value).map_err(|_| "invalid Google Calendar configuration")?;
        if !valid_id(&cfg.calendar_id, 320) {
            return Err("enter a literal Google Calendar ID or primary".into());
        }
        match cfg.operation {
            Operation::List => {
                if cfg.time_min.trim().is_empty() != cfg.time_max.trim().is_empty() {
                    return Err("set both Window start and Window end, or leave both blank for the next 7 days".into());
                }
                if !(1..=MAX_PAGES).contains(&cfg.max_pages.unwrap_or(5)) {
                    return Err(format!("maximum pages must be between 1 and {MAX_PAGES}"));
                }
            }
            Operation::Create => {
                if cfg
                    .summary
                    .as_deref()
                    .is_none_or(|summary| summary.trim().is_empty())
                    || cfg.start.is_empty()
                    || cfg.end.is_empty()
                {
                    return Err("enter the event title, start, and end".into());
                }
            }
            Operation::Update | Operation::Delete => {
                if cfg.event_id.is_empty() {
                    return Err("enter the provider event ID".into());
                }
                if cfg.operation == Operation::Delete && !cfg.confirm_delete {
                    return Err("confirm deletion for every input item".into());
                }
            }
        }
        Ok(cfg)
    }

    fn event(&self, scope: &Source) -> Result<Value, String> {
        let mut event = json!({});
        for (field, template, max) in [
            ("summary", &self.summary, 1024),
            ("description", &self.description, 8192),
            ("location", &self.location, 1024),
        ] {
            if let Some(template) = template {
                let text = render(field, template, scope)?;
                if text.len() > max
                    || (field == "summary"
                        && text.trim().is_empty()
                        && self.operation == Operation::Create)
                {
                    return Err(format!("invalid event {field} (maximum {max} bytes)"));
                }
                event[field] = Value::String(text);
            }
        }
        let start = render("start", &self.start, scope)?;
        let end = render("end", &self.end, scope)?;
        let zone = render("timeZone", &self.time_zone, scope)?;
        if self.operation == Operation::Create
            || !start.is_empty()
            || !end.is_empty()
            || !zone.is_empty()
        {
            let (mut start, mut end) = event_times(&start, &end, &zone)?;
            if self.operation == Operation::Update {
                // Google merges nested patch fields. Clear the other time
                // representation so an event can change between the two.
                for boundary in [&mut start, &mut end] {
                    if boundary["date"].is_string() {
                        boundary["dateTime"] = Value::Null;
                        boundary["timeZone"] = Value::Null;
                    } else {
                        boundary["date"] = Value::Null;
                    }
                }
            }
            event["start"] = start;
            event["end"] = end;
        }
        if event.as_object().is_some_and(|fields| fields.is_empty()) {
            return Err("enter at least one field to update".into());
        }
        Ok(event)
    }
}

fn render(field: &str, template: &str, source: &Source) -> Result<String, String> {
    if template.is_empty() {
        return Ok(String::new());
    }
    let raw = host::render(field, source)?;
    Ok(
        match serde_json::from_str::<Value>(&raw).map_err(|_| "invalid rendered value")? {
            Value::String(s) => s,
            Value::Null => String::new(),
            v => v.to_string(),
        },
    )
}

fn event_times(start: &str, end: &str, zone: &str) -> Result<(Value, Value), String> {
    let start_date = parse_date(start);
    let end_date = parse_date(end);
    match (start_date, end_date) {
        (Some(from), Some(to)) if from < to && zone.is_empty() => {
            return Ok((json!({"date":start}), json!({"date":end})));
        }
        (Some(_), _) | (_, Some(_)) => {
            return Err("all-day events require two YYYY-MM-DD dates, an exclusive end after the start, and no time zone".into());
        }
        _ => {}
    }
    let (from, to) = window(start, end)
        .map_err(|_| "timed events require RFC 3339 start and end timestamps with offsets, and end after start")?;
    let mut start = json!({"dateTime":start});
    let mut end = json!({"dateTime":end});
    if !zone.is_empty() {
        let timezone: chrono_tz::Tz = zone
            .parse()
            .map_err(|_| "enter a valid IANA event time zone")?;
        if [from, to]
            .iter()
            .any(|time| time.with_timezone(&timezone).offset().fix() != *time.offset())
        {
            return Err("event timestamp offsets must match the configured time zone".into());
        }
        start["timeZone"] = json!(zone);
        end["timeZone"] = json!(zone);
    }
    Ok((start, end))
}

fn parse_date(value: &str) -> Option<NaiveDate> {
    if value.len() != 10 {
        return None;
    }
    let date = NaiveDate::parse_from_str(value, "%Y-%m-%d").ok()?;
    (date.format("%Y-%m-%d").to_string() == value).then_some(date)
}

fn window(
    start: &str,
    end: &str,
) -> Result<(DateTime<chrono::FixedOffset>, DateTime<chrono::FixedOffset>), &'static str> {
    let error =
        "event window requires two RFC 3339 timestamps with offsets and an end after the start";
    if start.len() > 64 || end.len() > 64 {
        return Err(error);
    }
    let from = DateTime::parse_from_rfc3339(start).map_err(|_| error)?;
    let to = DateTime::parse_from_rfc3339(end).map_err(|_| error)?;
    (from < to).then_some((from, to)).ok_or(error)
}

fn next_week(now_ms: i64) -> Result<(String, String), String> {
    let start = DateTime::<Utc>::from_timestamp_millis(now_ms).ok_or("invalid worker time")?;
    let end = start
        .checked_add_signed(TimeDelta::days(7))
        .ok_or("event window is out of range")?;
    Ok((start.to_rfc3339(), end.to_rfc3339()))
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Page {
    #[serde(default)]
    items: Vec<Value>,
    next_page_token: Option<String>,
    time_zone: Option<String>,
}

impl GoogleCalendar {
    fn events(calendar: &str) -> Url {
        let mut url = Url::parse(BASE).unwrap();
        url.path_segments_mut()
            .unwrap()
            .push(calendar)
            .push("events");
        url
    }
    fn request(method: Method, url: Url, event: Option<Value>) -> Result<Value, String> {
        let mut headers = vec![("accept".into(), "application/json".into())];
        if event.is_some() {
            headers.push(("content-type".into(), "application/json".into()));
        }
        let reply = host::http_fetch(&host::HttpRequest {
            method: method.to_string(),
            url: url.into(),
            headers,
            body: event.map(|v| v.to_string().into_bytes()),
            timeout_ms: 30000,
            max_response_bytes: MAX_REPLY_BYTES as u32,
        })
        .map_err(|e| match e.as_str() {
            "request outside approved OAuth routes" if method == Method::DELETE => {
                "Delete event requires a Read and write Calendar account".into()
            }
            "plugin HTTP request failed" if method == Method::DELETE => {
                "deletion unconfirmed; check Calendar before resubmitting".into()
            }
            "plugin HTTP response exceeds requested limit" => {
                format!("response exceeds {MAX_REPLY_BYTES} bytes")
            }
            _ => e,
        })?;
        let status = StatusCode::from_u16(reply.status).map_err(|_| "invalid HTTP status")?;
        if !status.is_success() {
            return Err(http_error(status, &method, &reply.body));
        }
        if status == StatusCode::NO_CONTENT && reply.body.is_empty() {
            return Ok(Value::Null);
        }
        if method == Method::DELETE {
            return Err("unexpected delete response; check Calendar before resubmitting".into());
        }
        serde_json::from_slice(&reply.body).map_err(|_| "response is not valid JSON".into())
    }
    fn list(cfg: &Config, scope: &Source) -> Result<Vec<Value>, String> {
        let mut token = render("pageToken", &cfg.page_token, scope)?;
        let (min, max) = if cfg.time_min.trim().is_empty() {
            if !token.is_empty() {
                return Err(
                    "set Window start and Window end to the original page token's time range"
                        .into(),
                );
            }
            let now = match WINDOW_START.get() {
                Some(ms) => ms,
                None => {
                    let ms = host::now_ms()?;
                    WINDOW_START.set(Some(ms));
                    ms
                }
            };
            next_week(now)?
        } else {
            let min = render("timeMin", &cfg.time_min, scope)?;
            let max = render("timeMax", &cfg.time_max, scope)?;
            window(&min, &max)?;
            (min, max)
        };
        let mut url = Self::events(&cfg.calendar_id);
        url.query_pairs_mut().extend_pairs([
            ("timeMin", min.as_str()),
            ("timeMax", max.as_str()),
            ("singleEvents", "true"),
            ("orderBy", "startTime"),
            ("maxResults", &PAGE_SIZE.to_string()),
            (
                "fields",
                &format!("nextPageToken,timeZone,items({EVENT_FIELDS})"),
            ),
        ]);
        let mut seen = BTreeSet::new();
        let mut events = Vec::new();
        let mut time_zone = None;
        let mut remaining = MAX_OUTPUT_BYTES;
        for _ in 0..cfg.max_pages.unwrap_or(5) {
            let mut url = url.clone();
            if !token.is_empty() {
                if token.len() > 2048 || !seen.insert(token.clone()) {
                    return Err("Google Calendar returned an invalid or repeated page token".into());
                }
                url.query_pairs_mut().append_pair("pageToken", &token);
            }
            let body = Self::request(Method::GET, url, None)?;
            let page: Page =
                serde_json::from_value(body).map_err(|_| "invalid Google Calendar event page")?;
            if page.items.len() > PAGE_SIZE {
                return Err("Google Calendar exceeded the requested page size".into());
            }
            for event in page.items {
                check_event(&event)?;
                remaining = remaining
                    .checked_sub(output_size(&event)?)
                    .ok_or("Google Calendar events exceeded the output byte limit")?;
                events.push(event);
            }
            time_zone = time_zone.or(page.time_zone);
            token = page.next_page_token.unwrap_or_default();
            if token.len() > 2048 || seen.contains(&token) {
                return Err("Google Calendar returned an invalid or repeated page token".into());
            }
            if token.is_empty() {
                break;
            }
        }
        if cfg.combine_events {
            return Ok(vec![json!({
                "events":events,
                "nextPageToken":(!token.is_empty()).then_some(token),
                "timeZone":time_zone,
            })]);
        }
        Ok(events)
    }

    fn write(cfg: &Config, scope: &Source) -> Result<Value, String> {
        let mut url = Self::events(&cfg.calendar_id);
        let method = if matches!(cfg.operation, Operation::Update | Operation::Delete) {
            let event_id = render("eventId", &cfg.event_id, scope)?;
            if !valid_id(&event_id, 1024) {
                return Err("enter a valid provider event ID".into());
            }
            url.path_segments_mut()
                .expect("fixed HTTP endpoint")
                .push(&event_id);
            if cfg.operation == Operation::Delete {
                Self::request(Method::DELETE, url, None)?;
                return Ok(json!({"id":event_id,"deleted":true}));
            }
            Method::PATCH
        } else {
            Method::POST
        };
        url.query_pairs_mut().append_pair("fields", EVENT_FIELDS);
        let event = cfg.event(scope)?;
        let result = Self::request(method, url, Some(event))?;
        check_event(&result)?;
        Ok(result)
    }
}

fn http_error(status: StatusCode, method: &Method, body: &[u8]) -> String {
    // Google also reports rate limits as 403. Never echo provider messages or IDs.
    let quota = status == StatusCode::FORBIDDEN
        && serde_json::from_slice::<Value>(body).is_ok_and(|v| {
            matches!(
                v.pointer("/error/errors/0/reason").and_then(Value::as_str),
                Some("rateLimitExceeded" | "userRateLimitExceeded" | "quotaExceeded")
            )
        });
    let advice = match status {
        StatusCode::UNAUTHORIZED => "rejected the OAuth grant; authorize the credential again",
        StatusCode::TOO_MANY_REQUESTS => "rate limit reached; wait and reduce request frequency",
        _ if quota => "rate limit reached; wait and check the Calendar API quota",
        StatusCode::FORBIDDEN | StatusCode::NOT_FOUND => {
            "check the calendar, event ID, and permissions"
        }
        StatusCode::GONE if method == Method::DELETE => "the event may already be deleted",
        s if s.is_server_error() && method == Method::DELETE => {
            "service unavailable; check Calendar before resubmitting the deletion"
        }
        s if s.is_server_error() && method != Method::GET => {
            "service unavailable; check whether the change was saved before resubmitting"
        }
        s if s.is_server_error() => "service unavailable; try the read again later",
        _ => return format!("Google Calendar returned HTTP {status}"),
    };
    format!("Google Calendar returned HTTP {status}: {advice}")
}

fn check_event(event: &Value) -> Result<(), String> {
    if event["id"].as_str().is_none_or(str::is_empty) {
        return Err("Google Calendar returned an event without a provider ID".into());
    }
    Ok(())
}

// Match native value_size: count UTF-8 before escaping and charge scalar slots.
fn output_size(value: &Value) -> Result<usize, String> {
    fn size(value: &Value, depth: usize) -> Option<usize> {
        if depth > 64 {
            return None;
        }
        Some(match value {
            Value::String(s) => s.len() + 2,
            Value::Array(a) if a.len() <= 10_000 => a
                .iter()
                .try_fold(2 + a.len(), |n, v| Some(n + size(v, depth + 1)?))?,
            Value::Object(o) if o.len() <= 10_000 => {
                o.iter().try_fold(2 + o.len(), |n, (k, v)| {
                    Some(n + k.len() + 3 + size(v, depth + 1)?)
                })?
            }
            Value::Array(_) | Value::Object(_) => return None,
            _ => 24,
        })
    }
    size(value, 0)
        .filter(|n| *n <= 1024 * 1024)
        .map(|n| n + 1)
        .ok_or_else(|| "Google Calendar response exceeds the output byte limit".into())
}

// Each execution gets a fresh component instance shared by all batch windows.
thread_local! {
    static REMAINING: Cell<usize> = const { Cell::new(MAX_OUTPUT_BYTES) };
    static WINDOW_START: Cell<Option<i64>> = const { Cell::new(None) };
}
fn charge(value: &Value) -> Result<(), NodeError> {
    let left = output_size(value)
        .ok()
        .and_then(|n| REMAINING.get().checked_sub(n))
        .ok_or_else(|| {
            NodeError::Execution("Google Calendar results exceeded the output byte limit".into())
        })?;
    REMAINING.set(left);
    Ok(())
}

impl api::exports::wormation::node::node::Guest for GoogleCalendar {
    fn descriptors() -> Vec<Descriptor> {
        vec![Descriptor{kind:KIND.into(),display_name:"Google Calendar".into(),category:"Integrations".into(),description:"List, create, update or delete events on one Google Calendar.".into(),
        icon:"plugin:calendar".into(),inputs:vec!["main".into()],outputs:vec!["main".into()],dynamic_outputs:false,automatic_retry:false,
        requires:vec![Capability::Batch,Capability::Http,Capability::Expressions,Capability::Clock],
        config_schema:json!({"pagedReads":true,"lookups":{"calendarId":{
            "path":"/calendar/v3/users/me/calendarList",
            "query":{"maxResults":{"value":"25"},"fields":{"value":"nextPageToken,items(id,summary,summaryOverride,accessRole)"}},
            "page":{"cursor":"pageToken","next":"/nextPageToken"},
            "items":"/items","label":["/summaryOverride","/summary"],"value":"/id","detail":"/accessRole"
        }},"fields":[
                {"name":"calendarId","label":"Calendar","type":"string","runtimeExpression":false,"required":true,"placeholder":"primary","description":"Search by calendar name or enter primary or a full calendar ID. For group calendars, include the @group.calendar.google.com suffix."},
                {"name":"operation","label":"Operation","type":"select","default":"list","runtimeExpression":false,"description":"Create, Update and Delete need Read and write access and permission to edit this calendar. Each input item makes one change.",
                 "options":[{"value":"list","label":"List events"},{"value":"create","label":"Create event"},{"value":"update","label":"Update event"},{"value":"delete","label":"Delete event"}]},
                {"name":"timeMin","label":"Window start (RFC 3339)","type":"string","expression":true,"showIf":{"operation":["list"]},"placeholder":"Now","description":"Leave both dates blank for the next 7 days, or enter both timestamps with UTC offsets."},
                {"name":"timeMax","label":"Window end (RFC 3339)","type":"string","expression":true,"showIf":{"operation":["list"]},"placeholder":"7 days from now","description":"Events starting at or after this time are excluded. Example: 2027-01-08T00:00:00Z."},
                {"name":"maxPages","label":"Maximum pages (1–10)","type":"number","default":5,"runtimeExpression":false,"showIf":{"operation":["list"]},"description":"Each page holds up to 100 events. Use a fixed window and combine events to get a continuation token at the limit."},
                {"name":"pageToken","label":"Page token (optional)","type":"string","expression":true,"showIf":{"operation":["list"]},"description":"To resume a search, enter the same fixed start and end as the original request."},
                {"name":"combineEvents","label":"Combine events into one item","type":"boolean","widget":"checkbox","default":false,"runtimeExpression":false,"showIf":{"operation":["list"]},"description":"By default each event is a separate row. Enable to return an events array, nextPageToken and timeZone even when there are no events."},
                {"name":"eventId","label":"Provider event ID","type":"string","expression":true,"showIf":{"operation":["update","delete"]},"description":"Map id from List or Create on the same calendar. For one occurrence use its id. A recurringEventId targets the entire series. Google uses a separate iCalUID.","placeholder":"{{ $json.id }}"},
                {"name":"confirmDelete","label":"Confirm deletion","type":"boolean","widget":"checkbox","default":false,"runtimeExpression":false,"confirmationFor":"operation","showIf":{"operation":["delete"]},"description":"Delete one event per input row. Filter List results and check the row count first. A series ID can delete all occurrences. Google may notify guests."},
                {"name":"summary","label":"Title","type":"string","expression":true,"showIf":{"operation":["create","update"]},"description":"Required for Create. For Update, supply at least one change and omit unchanged fields. Maximum 1,024 bytes."},
                {"name":"description","label":"Description","type":"text","expression":true,"showIf":{"operation":["create","update"]},"description":"Up to 8,192 bytes. An explicit empty string clears the description on Update."},
                {"name":"location","label":"Location","type":"string","expression":true,"showIf":{"operation":["create","update"]},"description":"Up to 1,024 bytes. An explicit empty string clears the location on Update."},
                {"name":"start","label":"Start (date or RFC 3339)","type":"string","expression":true,"showIf":{"operation":["create","update"]},"description":"Set both dates for Create or to reschedule. Use 2027-01-05 for all day or 2027-01-05T09:00:00+01:00 for a timed event."},
                {"name":"end","label":"End (date or RFC 3339)","type":"string","expression":true,"showIf":{"operation":["create","update"]},"description":"Use the same format as Start. For an all-day event, enter the first date after the event."},
                {"name":"timeZone","label":"IANA time zone (optional)","type":"string","widget":"timezone","clearable":true,"expression":true,"showIf":{"operation":["create","update"]},"description":"Leave blank for all-day events. For timed events, both offsets must match this zone on their respective dates."}
        ]}).to_string()}]
    }
    fn output_ports(_: String, _: String) -> Vec<String> {
        vec!["main".into()]
    }
    fn execute(kind: String, ctx: Context) -> Result<NodeResult, NodeError> {
        if kind != KIND || ctx.resumed {
            return Err(NodeError::Config(
                "Expected a fresh Google Calendar invocation".into(),
            ));
        }
        let batch = ctx
            .batch
            .ok_or_else(|| NodeError::Config("Expected a batch window".into()))?;
        let config = Config::parse(&ctx.config).map_err(NodeError::Config)?;
        let mut rows = Vec::new();
        for port in ctx.inputs.iter().filter(|p| p.port == "main") {
            let items: Vec<serde::de::IgnoredAny> = serde_json::from_str(&port.items)
                .map_err(|_| NodeError::Config("Invalid input".into()))?;
            for index in 0..items.len() {
                let source = Source {
                    port: "main".into(),
                    index: batch.offset + index as u32,
                };
                let result = match config.operation {
                    Operation::List => Self::list(&config, &source),
                    _ => Self::write(&config, &source).map(|event| vec![event]),
                };
                match result {
                    Ok(items) => {
                        for item in items {
                            charge(&item)?;
                            rows.push(Outcome::Item(OutputItem {
                                port: "main".into(),
                                item: item.to_string(),
                                origin: Some(source.clone()),
                            }));
                        }
                    }
                    Err(message) => {
                        rows.push(Outcome::Failure(ItemError {
                            origin: source,
                            message,
                        }));
                        if !ctx.collect_item_errors {
                            break;
                        }
                    }
                }
            }
        }
        Ok(NodeResult::Output(rows))
    }
}
api::export_v3!(GoogleCalendar with_types_in api);

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn error_advice_distinguishes_quota_from_access_and_protects_writes() {
        let body =
            br#"{"error":{"message":"private","errors":[{"reason":"userRateLimitExceeded"}]}}"#;
        for (status, method, expected) in [
            (403, Method::GET, "quota"),
            (404, Method::GET, "permissions"),
            (429, Method::POST, "rate limit"),
            (503, Method::GET, "try the read again later"),
            (503, Method::PATCH, "check whether the change was saved"),
            (503, Method::DELETE, "check Calendar before resubmitting"),
            (410, Method::DELETE, "already be deleted"),
        ] {
            let message = http_error(StatusCode::from_u16(status).unwrap(), &method, body);
            assert!(message.contains(expected) && message.contains(&status.to_string()));
            assert!(!message.contains("private"));
        }
        assert!(
            http_error(StatusCode::FORBIDDEN, &Method::GET, b"private").contains("permissions")
        );
    }

    #[test]
    fn form_explains_each_field_and_uses_only_calendar_discovery() {
        use api::exports::wormation::node::node::Guest;
        let descriptor = GoogleCalendar::descriptors().pop().unwrap();
        let schema: Value = serde_json::from_str(&descriptor.config_schema).unwrap();
        assert_eq!(schema["lookups"].as_object().unwrap().len(), 1);
        assert_eq!(
            schema["lookups"]["calendarId"]["path"],
            "/calendar/v3/users/me/calendarList"
        );
        for field in schema["fields"].as_array().unwrap() {
            assert_ne!(field["name"], "credential");
            assert!(
                field["description"]
                    .as_str()
                    .is_some_and(|s| !s.trim().is_empty()),
                "{field}"
            );
        }
    }

    #[test]
    fn delete_requires_static_confirmation_and_provider_id() {
        let mut cfg =
            json!({"operation":"delete","calendarId":"primary","eventId":"{{ $json.id }}"});
        assert!(Config::parse(&cfg.to_string()).is_err());
        for value in [
            json!(false),
            json!("true"),
            json!("{{ $json.ok }}"),
            json!(1),
            Value::Null,
        ] {
            cfg["confirmDelete"] = value;
            assert!(Config::parse(&cfg.to_string()).is_err());
        }
        cfg["confirmDelete"] = json!(true);
        assert!(Config::parse(&cfg.to_string()).is_ok());
        cfg["eventId"] = json!("");
        assert!(Config::parse(&cfg.to_string()).is_err());
        cfg.as_object_mut().unwrap().remove("eventId");
        assert!(Config::parse(&cfg.to_string()).is_err());
        assert!(valid_id(&"a".repeat(1024), 1024));
        assert!(!valid_id(&"a".repeat(1025), 1024));
        assert!(valid_id("abc_20270301T103000Z", 1024));
        for id in ["", ".", "..", "a/b", "a%2fb", "a?sendUpdates=all", "a b"] {
            assert!(!valid_id(id, 1024));
        }
    }

    #[test]
    fn delete_form_only_exposes_target_and_confirmation() {
        use api::exports::wormation::node::node::Guest;
        let descriptor = GoogleCalendar::descriptors().pop().unwrap();
        let schema: Value = serde_json::from_str(&descriptor.config_schema).unwrap();
        let fields = schema["fields"].as_array().unwrap();
        let visible: Vec<_> = fields
            .iter()
            .filter(|f| {
                f["showIf"]["operation"]
                    .as_array()
                    .is_none_or(|ops| ops.iter().any(|op| op == "delete"))
            })
            .collect();
        let [calendar, operation, event, confirm] = visible.as_slice() else {
            panic!("unexpected Delete fields: {visible:?}");
        };
        assert_eq!(calendar["name"], "calendarId");
        assert_eq!(calendar["runtimeExpression"], false);
        assert_eq!(operation["default"], "list");
        assert!(
            operation["options"]
                .as_array()
                .unwrap()
                .iter()
                .any(|op| op["value"] == "delete")
        );
        assert_eq!(event["name"], "eventId");
        assert_eq!(event["expression"], true);
        assert_eq!(confirm["name"], "confirmDelete");
        assert_eq!(confirm["showIf"], json!({"operation":["delete"]}));
        assert_eq!(confirm["widget"], "checkbox");
        assert_eq!(confirm["default"], false);
        assert_eq!(confirm["runtimeExpression"], false);
        assert_eq!(confirm["confirmationFor"], "operation");
    }

    #[test]
    fn list_defaults_to_seven_days_only_when_both_dates_are_blank() {
        let mut cfg = json!({"operation":"list","calendarId":"team@group.calendar.google.com"});
        assert!(Config::parse(&cfg.to_string()).is_ok());
        cfg["timeMin"] = json!(" ");
        cfg["timeMax"] = json!("");
        assert!(Config::parse(&cfg.to_string()).is_ok());
        for field in ["timeMin", "timeMax"] {
            let mut partial = cfg.clone();
            partial[field] = json!("2026-03-28T12:00:00Z");
            assert!(Config::parse(&partial.to_string()).is_err());
        }
        let start = DateTime::parse_from_rfc3339("2026-03-28T12:00:00Z").unwrap();
        let (min, max) = next_week(start.timestamp_millis()).unwrap();
        assert_eq!(min, "2026-03-28T12:00:00+00:00");
        assert_eq!(max, "2026-04-04T12:00:00+00:00");
    }

    #[test]
    fn calendar_is_literal_and_pages_are_bounded() {
        let mut cfg = json!({"calendarId":"group#work@example.com","timeMin":"a","timeMax":"b"});
        assert!(Config::parse(&cfg.to_string()).is_ok());
        assert!(
            GoogleCalendar::events(cfg["calendarId"].as_str().unwrap())
                .path()
                .ends_with("/group%23work@example.com/events")
        );
        cfg["maxPages"] = json!(11);
        assert!(Config::parse(&cfg.to_string()).is_err());
        for id in ["..", "a/b", "{{ $json.id }}", "a%2fb", ""] {
            assert!(!valid_id(id, 320));
        }
    }

    #[test]
    fn event_ids_are_required_even_when_ical_uid_is_present() {
        assert!(check_event(&json!({"id":"abc_123","iCalUID":"series"})).is_ok());
        for value in [
            json!({"iCalUID":"series"}),
            json!({"id":""}),
            json!({"id":7}),
            json!([{"id":"abc_123"}]),
            Value::Null,
        ] {
            assert!(check_event(&value).is_err());
        }
    }

    #[test]
    fn event_times_preserve_local_offsets_and_exclusive_dates() {
        let start = "2026-03-29T01:30:00+01:00";
        let end = "2026-03-29T03:30:00+02:00";
        let zone = "Europe/Berlin";
        assert_eq!(
            event_times(start, end, zone).unwrap(),
            (
                json!({"dateTime":start,"timeZone":zone}),
                json!({"dateTime":end,"timeZone":zone})
            )
        );
        assert_eq!(
            event_times("2026-04-01", "2026-04-03", "").unwrap(),
            (json!({"date":"2026-04-01"}), json!({"date":"2026-04-03"}))
        );
    }

    #[test]
    fn boundaries_check_both_offsets_across_dst() {
        let start = "2026-03-29T01:30:00+01:00";
        assert!(
            event_times(
                "2026-03-29T01:30:00+02:00",
                "2026-03-29T03:30:00+02:00",
                "Europe/Berlin"
            )
            .is_err()
        );
        assert!(event_times(start, "2026-03-29T03:30:00+01:00", "Europe/Berlin").is_err());
        assert!(event_times("2026-02-29", "2026-03-01", "").is_err());
        assert!(event_times("2026-01-01", "2026-01-01", "").is_err());
        assert!(event_times("2026-01-01", "2026-01-02", "UTC").is_err());
    }

    #[test]
    fn output_budget_counts_nested_values_and_batch_framing() {
        assert_eq!(
            output_size(&json!({"id":"ä","a":[null]})).unwrap(),
            3 + 6 + 4 + 5 + 3 + 24
        );
        let item = json!("x".repeat(1024 * 1024 - 3));
        charge(&item).unwrap();
        charge(&item).unwrap();
        assert!(charge(&Value::Null).is_err());
        assert!(output_size(&json!("x".repeat(1024 * 1024 - 1))).is_err());
    }
}
