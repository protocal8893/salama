//! Form bodies: `application/x-www-form-urlencoded` and `multipart/form-data` (file uploads).
//!
//! The whole body is already in memory (at most `max_body_bytes`), so the parts are slices of it:
//! an uploaded file is copied once, when the handler gets it.

use std::sync::Arc;

use bytes::Bytes;
use memchr::memmem;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use serde_json::Value;

use crate::{coerce_str, percent_decode, small_input, verr, Kind, Loc, VErr, ValidationError, MAX_VALIDATION_ERRORS};

/// As Starlette: more parts than this in one multipart body is refused.
const MAX_FILES: usize = 1000;
const MAX_FIELDS: usize = 1000;
/// The headers of one part.
const MAX_PART_HEADERS: usize = 16 * 1024;

pub(crate) struct Upload {
    pub filename: String,
    pub content_type: Option<String>,
    pub headers: Vec<(String, String)>,
    pub data: Bytes,
}

#[derive(Clone)]
pub(crate) enum Part {
    Text(String),
    File(Arc<Upload>),
}

impl Part {
    /// What a browser sends for a file input where nothing was chosen.
    fn is_unchosen_file(&self) -> bool {
        matches!(self, Part::File(f) if f.filename.is_empty() && f.data.is_empty())
    }
}

pub(crate) type Form = Vec<(String, Part)>;

/// `form-data; name="a"; filename="x;y.txt"` -> ("form-data", [("name", "a"), ("filename", "x;y.txt")])
fn header_params(v: &str) -> (String, Vec<(String, String)>) {
    let mut pieces = Vec::new();
    let mut cur = String::new();
    let mut quoted = false;
    let mut chars = v.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            // only \" is an escape: a Windows path in a file name keeps its backslashes
            '\\' if quoted && chars.peek() == Some(&'"') => {
                chars.next();
                cur.push('"');
            }
            '"' => quoted = !quoted,
            ';' if !quoted => pieces.push(std::mem::take(&mut cur)),
            c => cur.push(c),
        }
    }
    pieces.push(cur);
    let mut it = pieces.into_iter();
    let main = it.next().unwrap_or_default().trim().to_ascii_lowercase();
    let params = it
        .filter_map(|p| p.split_once('=').map(|(k, v)| (k.trim().to_ascii_lowercase(), v.trim().to_owned())))
        .collect();
    (main, params)
}

fn param<'a>(params: &'a [(String, String)], name: &str) -> Option<&'a str> {
    params.iter().find(|(k, _)| k == name).map(|(_, v)| v.as_str())
}

/// The fields of a form body, in order. Any other content type has none. Err: the body is broken (400).
pub(crate) fn parse(content_type: &str, body: &Bytes) -> Result<Form, String> {
    let (main, params) = header_params(content_type);
    match main.as_str() {
        "application/x-www-form-urlencoded" => {
            let text = String::from_utf8_lossy(body);
            Ok(text
                .split('&')
                .filter(|s| !s.is_empty())
                .map(|pair| {
                    let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
                    (percent_decode(k), Part::Text(percent_decode(v)))
                })
                .collect())
        }
        "multipart/form-data" => match param(&params, "boundary") {
            Some(b) if !b.is_empty() => multipart(b, body),
            _ => Err("Missing boundary in multipart.".into()),
        },
        _ => Ok(Vec::new()),
    }
}

/// What follows a delimiter at `at`: Some(None) = the end of the body, Some(Some(i)) = a part
/// whose headers start at `i`, None = not a delimiter (its text only starts like one).
fn after_delimiter(body: &[u8], mut at: usize) -> Option<Option<usize>> {
    if body[at..].starts_with(b"--") {
        return Some(None);
    }
    while matches!(body.get(at), Some(b' ' | b'\t')) {
        at += 1;
    }
    body[at..].starts_with(b"\r\n").then_some(Some(at + 2))
}

fn multipart(boundary: &str, body: &Bytes) -> Result<Form, String> {
    let broken = || "There was an error parsing the body".to_owned();
    let delimiter = format!("\r\n--{boundary}");
    let finder = memmem::Finder::new(delimiter.as_bytes());
    // the next real delimiter from `from` on: (where the content before it ends, what follows it)
    let next = |mut from: usize| -> Option<(usize, Option<usize>)> {
        loop {
            let i = from + finder.find(&body[from..])?;
            if let Some(after) = after_delimiter(body, i + delimiter.len()) {
                return Some((i, after));
            }
            from = i + 2;
        }
    };
    let first = &delimiter.as_bytes()[2..];
    let mut state = if body.starts_with(first) { after_delimiter(body, first.len()) } else { None };
    if state.is_none() {
        state = next(0).map(|(_, after)| after); // text before the first part is ignored
    }
    let mut state = state.ok_or_else(broken)?;
    let mut out = Form::new();
    let (mut files, mut fields) = (0, 0);
    while let Some(start) = state {
        let window = &body[start..body.len().min(start + MAX_PART_HEADERS)];
        let head_len = memmem::find(window, b"\r\n\r\n").ok_or_else(broken)?;
        let head = String::from_utf8_lossy(&window[..head_len]);
        let content = start + head_len + 4;
        let (end, after) = next(content).ok_or_else(broken)?;

        let headers: Vec<(String, String)> = head
            .split("\r\n")
            .filter_map(|l| l.split_once(':'))
            .map(|(k, v)| (k.trim().to_ascii_lowercase(), v.trim().to_owned()))
            .collect();
        let (_, params) = header_params(param(&headers, "content-disposition").unwrap_or(""));
        let name = param(&params, "name")
            .ok_or("The Content-Disposition header field \"name\" must be provided.")?
            .to_owned();
        let filename = match param(&params, "filename") {
            Some(f) => Some(f.to_owned()),
            // filename*=UTF-8''na%C3%AFve.txt
            None => param(&params, "filename*").and_then(|f| f.splitn(3, '\'').nth(2)).map(|f| percent_decode(&f.replace('+', "%2B"))),
        };
        let data = body.slice(content..end);
        let part = match filename {
            Some(filename) => {
                files += 1;
                let content_type = param(&headers, "content-type").map(str::to_owned);
                Part::File(Arc::new(Upload { filename, content_type, headers, data }))
            }
            None => {
                fields += 1;
                Part::Text(String::from_utf8_lossy(&data).into_owned())
            }
        };
        if files > MAX_FILES {
            return Err(format!("Too many files. Maximum number of files is {MAX_FILES}."));
        }
        if fields > MAX_FIELDS {
            return Err(format!("Too many fields. Maximum number of fields is {MAX_FIELDS}."));
        }
        out.push((name, part));
        state = after;
    }
    Ok(out)
}

// ------------------------------------------------------------ validation

/// A checked form parameter.
pub(crate) enum FormVal {
    Json(Value),
    One(Part),
    Many(Vec<Part>),
}

fn is_file_kind(k: &Kind) -> bool {
    match k {
        Kind::Upload(_) | Kind::Bytes | Kind::FormAny(_) => true,
        Kind::List(k) | Kind::Optional(k) => is_file_kind(k),
        _ => false,
    }
}

/// The type error for a file sent where `kind` expects text.
fn not_a_file(kind: &Kind) -> VErr {
    match kind {
        Kind::Optional(k) | Kind::Constrained(k, _) => not_a_file(k),
        Kind::Int => verr("int_type", "Input should be a valid integer"),
        Kind::Float => verr("float_type", "Input should be a valid number"),
        Kind::Bool => verr("bool_type", "Input should be a valid boolean"),
        _ => verr("string_type", "Input should be a valid string"),
    }
}

fn check_file(kind: &Kind, part: &Part) -> Result<(), VErr> {
    match (kind, part) {
        (Kind::Optional(k), p) => check_file(k, p),
        (Kind::Upload(_), Part::Text(_)) => {
            Err(verr("value_error", "Value error, Expected UploadFile, received: <class 'str'>"))
        }
        _ => Ok(()),
    }
}

/// One parameter from the form; None: not sent (an empty text field or a file input without a file counts as not sent, as in FastAPI).
/// Err(("", "")): the errors are already in `errs`.
pub(crate) fn value(kind: &Kind, name: &str, form: &Form, errs: &mut Vec<ValidationError>) -> Option<Result<FormVal, VErr>> {
    let mut push = |ix: Option<usize>, err: VErr, part: &Part| {
        if errs.len() < MAX_VALIDATION_ERRORS {
            let mut loc: Vec<Loc> = vec!["body".into(), name.into()];
            loc.extend(ix.map(Loc::Index));
            let input = match part {
                Part::Text(t) => small_input(&Value::String(t.clone())),
                Part::File(_) => None,
            };
            errs.push(ValidationError { loc, err, input });
        }
    };
    let mut sent = form.iter().filter(|(k, _)| k == name).map(|(_, p)| p);
    if crate::is_list(kind) {
        let parts: Vec<&Part> = sent.filter(|p| !p.is_unchosen_file()).collect();
        if parts.is_empty() {
            return None;
        }
        let mut inner = kind;
        let mut cons = None;
        while let Kind::Optional(k) | Kind::Constrained(k, _) = inner {
            if let Kind::Constrained(_, c) = inner {
                cons = Some(c);
            }
            inner = k;
        }
        let Kind::List(item) = inner else { return None };
        let mut bad = false;
        if is_file_kind(item) {
            for (i, p) in parts.iter().enumerate() {
                if let Err(e) = check_file(item, p) {
                    bad = true;
                    push(Some(i), e, p);
                }
            }
            return Some(if bad { Err(verr("", "")) } else { Ok(FormVal::Many(parts.into_iter().cloned().collect())) });
        }
        let mut out = Vec::with_capacity(parts.len());
        for (i, p) in parts.iter().enumerate() {
            let r = match p {
                Part::Text(t) => coerce_str(item, t),
                Part::File(_) => Err(not_a_file(item)),
            };
            match r {
                Ok(v) => out.push(v),
                Err(e) => {
                    bad = true;
                    push(Some(i), e, p);
                }
            }
        }
        if bad {
            return Some(Err(verr("", "")));
        }
        let v = Value::Array(out);
        return Some(match cons.and_then(|c| crate::check_constraints(&v, c)) {
            Some(e) => Err(e),
            None => Ok(FormVal::Json(v)),
        });
    }
    let part = sent.next_back()?; // the last one wins, as in Starlette
    if part.is_unchosen_file() || matches!(part, Part::Text(t) if t.is_empty()) {
        return None;
    }
    let r = if is_file_kind(kind) {
        check_file(kind, part).map(|()| FormVal::One(part.clone()))
    } else {
        match part {
            Part::Text(t) => coerce_str(kind, t).map(FormVal::Json),
            Part::File(_) => Err(not_a_file(kind)),
        }
    };
    Some(r.map_err(|e| {
        push(None, e, part);
        verr("", "")
    }))
}

// ------------------------------------------------------------ to Python

/// `upload`: the UploadFile class.
fn part_to_py<'py>(py: Python<'py>, upload: &Bound<'py, PyAny>, part: &Part) -> PyResult<Bound<'py, PyAny>> {
    match part {
        Part::Text(t) => Ok(PyString::new(py, t).into_any()),
        Part::File(f) => {
            let headers = PyDict::new(py);
            for (k, v) in &f.headers {
                headers.set_item(k, v)?;
            }
            upload.call1((&f.filename, &f.content_type, headers, PyBytes::new(py, &f.data)))
        }
    }
}

pub(crate) fn to_py<'py>(py: Python<'py>, kind: &Kind, part: &Part) -> PyResult<Bound<'py, PyAny>> {
    match (kind, part) {
        (Kind::Optional(k) | Kind::List(k), p) => to_py(py, k, p),
        (Kind::Upload(c) | Kind::FormAny(c), p) => part_to_py(py, c.bind(py), p),
        (_, Part::Text(t)) => Ok(PyBytes::new(py, t.as_bytes()).into_any()),
        (_, Part::File(f)) => Ok(PyBytes::new(py, &f.data).into_any()),
    }
}

/// Every field, for a form model and `Request.form()`: [(name, str or UploadFile), ...]
pub(crate) fn all_to_py<'py>(py: Python<'py>, upload: &Bound<'py, PyAny>, form: &Form) -> PyResult<Bound<'py, PyAny>> {
    let out = PyList::empty(py);
    for (k, p) in form {
        out.append((k, part_to_py(py, upload, p)?))?;
    }
    Ok(out.into_any())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(boundary: &str, body: &[u8]) -> Result<Vec<(String, Option<String>, Vec<u8>)>, String> {
        let ct = format!("multipart/form-data; boundary={boundary}");
        parse(&ct, &Bytes::copy_from_slice(body)).map(|f| {
            f.into_iter()
                .map(|(k, p)| match p {
                    Part::Text(t) => (k, None, t.into_bytes()),
                    Part::File(u) => (k, Some(u.filename.clone()), u.data.to_vec()),
                })
                .collect()
        })
    }

    #[test]
    fn parts() {
        let b = b"--XX\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\n1\r\n--XX\r\ncontent-disposition: form-data; name=\"f\"; filename=\"x;\\\"y.txt\"\r\nContent-Type: text/plain\r\n\r\nl1\r\n--XXY\r\n-- XX\r\n\r\n--XX--\r\n";
        assert_eq!(
            run("XX", b).unwrap(),
            vec![("a".into(), None, b"1".to_vec()), ("f".into(), Some("x;\"y.txt".into()), b"l1\r\n--XXY\r\n-- XX\r\n".to_vec())]
        );
        assert_eq!(run("\"X X\"", b"--X X--").unwrap(), vec![]);
        let empty = b"pre\r\n--XX\r\nContent-Disposition: form-data; name=\"f\"; filename=\"\"\r\n\r\n\r\n--XX--";
        assert_eq!(run("XX", empty).unwrap(), vec![("f".into(), Some("".into()), vec![])]);
    }

    #[test]
    fn broken() {
        for b in [
            &b""[..],
            b"--",
            b"--XX",
            b"--XX\r\n",
            b"--XX\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\n1",
            b"--XX\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\n1\r\n--XX",
            b"--XX\r\nContent-Disposition: form-data\r\n\r\n1\r\n--XX--",
            b"--XX\r\n\r\n1\r\n--XX--",
        ] {
            assert!(run("XX", b).is_err(), "{:?}", String::from_utf8_lossy(b));
        }
        assert!(parse("multipart/form-data", &Bytes::from_static(b"--XX--")).is_err());
    }

    #[test]
    fn every_cut_is_safe() {
        let b = b"--XX\r\nContent-Disposition: form-data; name=\"f\"; filename=\"a\"\r\n\r\ndata\r\n--XX--\r\n";
        for i in 0..b.len() {
            let _ = run("XX", &b[..i]);
            let _ = run("XX", &b[i..]);
        }
    }
}
