//! `salama.Postgres`: a Postgres pool in Rust (tokio-postgres + deadpool), shared by every thread
//! and event loop of the process.
//!
//! Queries run on a small tokio runtime of their own. Parameters are taken from Python while the
//! caller holds its thread state; rows are decoded and, for the `*_json` calls, encoded as JSON
//! without touching Python at all. The result reaches the caller's asyncio future through
//! `loop.call_soon_threadsafe`.

use std::fmt::Write as _;
use std::sync::{Arc, LazyLock};

use bytes::BytesMut;
use chrono::{DateTime, Datelike, NaiveDate, NaiveDateTime, Timelike, Utc};
use deadpool_postgres::{Manager, ManagerConfig, Pool, RecyclingMethod};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDate, PyDateTime, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple, PyTzInfo};
use tokio_postgres::types::{to_sql_checked, FromSql, IsNull, ToSql, Type};

pub(crate) static RUNTIME: LazyLock<tokio::runtime::Runtime> = LazyLock::new(|| {
    // SALAMA_PG_THREADS, default half the CPUs (at least 2): they decode rows and build results
    let cpus = std::thread::available_parallelism().map(|n| n.get()).unwrap_or(2);
    let threads = std::env::var("SALAMA_PG_THREADS").ok().and_then(|v| v.parse().ok()).unwrap_or((cpus / 2).max(2));
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(threads)
        .thread_name("salama-pg")
        // Give each runtime thread a Python thread state for its whole life. Without it every
        // Python::attach (one per query result) creates and destroys a thread state, which is
        // costly, above all on free-threaded Python.
        .on_thread_start(|| unsafe {
            if pyo3::ffi::Py_IsInitialized() != 0 {
                let _ = pyo3::ffi::PyGILState_Ensure();
                pyo3::ffi::PyEval_SaveThread();
            }
        })
        .enable_all()
        .build()
        .expect("tokio runtime for salama.Postgres")
});

/// The pool behind one `salama.Postgres(url)`.
#[pyclass(frozen, module = "salama.salama_core")]
pub struct PgPool {
    pool: Pool,
    /// numeric columns as exact decimal text (Python Decimal) instead of float
    decimal: bool,
}

#[pyfunction]
#[pyo3(signature = (url, max_size = 16, decimal = false))]
pub fn pg_pool(url: &str, max_size: usize, decimal: bool) -> PyResult<PgPool> {
    let (cfg, tls) = crate::tls::parse_dsn(url).map_err(|e| PyValueError::new_err(format!("Postgres URL: {e}")))?;
    let mgr = Manager::from_config(cfg, tls, ManagerConfig { recycling_method: RecyclingMethod::Fast });
    let _guard = RUNTIME.enter();
    // a database that is down or saturated gives errors after a while instead of hanging forever
    let pool = Pool::builder(mgr)
        .max_size(max_size.max(1))
        .wait_timeout(Some(std::time::Duration::from_secs(30)))
        .create_timeout(Some(std::time::Duration::from_secs(10)))
        .recycle_timeout(Some(std::time::Duration::from_secs(10)))
        .runtime(deadpool_postgres::Runtime::Tokio1)
        .build()
        .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
    Ok(PgPool { pool, decimal })
}

#[pymethods]
impl PgPool {
    /// (size, available, waiting)
    fn status(&self) -> (usize, isize, usize) {
        let s = self.pool.status();
        (s.size, s.available as isize, s.waiting)
    }

    fn close(&self) {
        self.pool.close();
    }
}

// ------------------------------------------------------------------ parameters

#[derive(Debug)]
enum Param {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(String),
    DateTime(DateTime<Utc>),
    Date(NaiveDate),
    TextList(Vec<String>),
    IntList(Vec<i64>),
    /// decimal.Decimal, as plain decimal text ("-12.50")
    Numeric(String),
}

fn param_from_py(v: &Bound<'_, PyAny>) -> PyResult<Param> {
    if v.is_none() {
        return Ok(Param::Null);
    }
    if let Ok(b) = v.cast::<PyBool>() {
        return Ok(Param::Bool(b.is_true()));
    }
    if v.cast::<PyInt>().is_ok() {
        return Ok(Param::Int(v.extract()?));
    }
    if let Ok(f) = v.cast::<PyFloat>() {
        return Ok(Param::Float(f.value()));
    }
    if let Ok(s) = v.cast::<PyString>() {
        return Ok(Param::Text(s.to_str()?.to_owned()));
    }
    if v.cast::<PyDateTime>().is_ok() {
        let iso: String = v.call_method0("isoformat")?.extract()?;
        return match DateTime::parse_from_rfc3339(&iso) {
            Ok(d) => Ok(Param::DateTime(d.with_timezone(&Utc))),
            // naive datetime: taken as UTC
            Err(_) => NaiveDateTime::parse_from_str(&iso, "%Y-%m-%dT%H:%M:%S%.f")
                .map(|n| Param::DateTime(n.and_utc()))
                .map_err(|e| PyValueError::new_err(format!("datetime {iso}: {e}"))),
        };
    }
    if v.get_type().name()? == "Decimal" && v.get_type().module()? == "decimal" {
        let text: String = v.call_method1("__format__", ("f",))?.extract()?;
        return Ok(Param::Numeric(text));
    }
    if v.cast::<PyDate>().is_ok() {
        let iso: String = v.call_method0("isoformat")?.extract()?;
        return NaiveDate::parse_from_str(&iso, "%Y-%m-%d")
            .map(Param::Date)
            .map_err(|e| PyValueError::new_err(format!("date {iso}: {e}")));
    }
    if v.cast::<PyList>().is_ok() || v.cast::<PyTuple>().is_ok() {
        let items: Vec<Bound<'_, PyAny>> = v.try_iter()?.collect::<PyResult<_>>()?;
        if items.iter().all(|i| i.cast::<PyInt>().is_ok() && i.cast::<PyBool>().is_err()) {
            return Ok(Param::IntList(items.iter().map(|i| i.extract()).collect::<PyResult<_>>()?));
        }
        return Ok(Param::TextList(items.iter().map(|i| Ok(i.str()?.to_str()?.to_owned())).collect::<PyResult<_>>()?));
    }
    if let Ok(e) = v.getattr("value") {
        // Enum member
        return param_from_py(&e);
    }
    Err(PyValueError::new_err(format!("cannot send a {} to Postgres", v.get_type().name()?)))
}

/// NULL for a parameter of any type.
#[derive(Debug)]
struct Null;

impl ToSql for Null {
    fn to_sql(&self, _: &Type, _: &mut BytesMut) -> Result<IsNull, Box<dyn std::error::Error + Sync + Send>> {
        Ok(IsNull::Yes)
    }
    fn accepts(_: &Type) -> bool {
        true
    }
    to_sql_checked!();
}

type Boxed = Box<dyn ToSql + Sync + Send>;

/// Convert a parameter to what the prepared statement says that position expects.
fn bind(p: &Param, ty: &Type) -> Result<Boxed, String> {
    let bad = || {
        let mut shown = format!("{p:?}");
        if let Some((cut, _)) = shown.char_indices().nth(200) {
            shown.truncate(cut); // e.g. a long list
            shown.push_str("...");
        }
        format!("parameter {shown} does not fit a Postgres {ty}")
    };
    Ok(match (p, ty) {
        (Param::Null, _) => Box::new(Null),
        (Param::Bool(b), &Type::BOOL) => Box::new(*b),
        (Param::Int(i), &Type::INT2) => Box::new(i16::try_from(*i).map_err(|_| bad())?),
        (Param::Int(i), &Type::INT4) => Box::new(i32::try_from(*i).map_err(|_| bad())?),
        (Param::Int(i), &Type::INT8) => Box::new(*i),
        (Param::Int(i), &Type::FLOAT4) => Box::new(*i as f32),
        (Param::Int(i), &Type::FLOAT8) => Box::new(*i as f64),
        (Param::Float(f), &Type::FLOAT4) => Box::new(*f as f32),
        (Param::Float(f), &Type::FLOAT8) => Box::new(*f),
        (Param::Bool(b), t) if is_text(t) => Box::new(b.to_string()),
        (Param::Int(i), t) if is_text(t) => Box::new(i.to_string()),
        (Param::Float(f), t) if is_text(t) => Box::new(f.to_string()),
        (Param::Text(s), t) if is_text(t) => Box::new(s.clone()),
        (Param::Text(s), &Type::INT4) => Box::new(s.parse::<i32>().map_err(|_| bad())?),
        (Param::Text(s), &Type::INT8) => Box::new(s.parse::<i64>().map_err(|_| bad())?),
        (Param::Text(s), &Type::JSON | &Type::JSONB) => {
            Box::new(serde_json::from_str::<serde_json::Value>(s).map_err(|e| e.to_string())?)
        }
        (Param::DateTime(d), &Type::TIMESTAMPTZ) => Box::new(*d),
        (Param::DateTime(d), &Type::TIMESTAMP) => Box::new(d.naive_utc()),
        (Param::DateTime(d), &Type::DATE) => Box::new(d.date_naive()),
        (Param::Date(d), &Type::DATE) => Box::new(*d),
        (Param::Date(d), &Type::TIMESTAMPTZ) => Box::new(d.and_hms_opt(0, 0, 0).unwrap().and_utc()),
        (Param::TextList(v), &Type::TEXT_ARRAY | &Type::VARCHAR_ARRAY) => Box::new(v.clone()),
        (Param::IntList(v), &Type::INT4_ARRAY) => {
            Box::new(v.iter().map(|i| i32::try_from(*i)).collect::<Result<Vec<_>, _>>().map_err(|_| bad())?)
        }
        (Param::IntList(v), &Type::INT8_ARRAY) => Box::new(v.clone()),
        (Param::IntList(v), &Type::TEXT_ARRAY) => Box::new(v.iter().map(|i| i.to_string()).collect::<Vec<_>>()),
        (Param::Numeric(t), &Type::NUMERIC) => Box::new(NumericText::parse(t).ok_or_else(bad)?),
        (Param::Int(i), &Type::NUMERIC) => Box::new(NumericText::parse(&i.to_string()).ok_or_else(bad)?),
        (Param::Float(f), &Type::NUMERIC) if f.is_finite() => Box::new(NumericText::parse(&f.to_string()).ok_or_else(bad)?),
        (Param::Text(t), &Type::NUMERIC) => Box::new(NumericText::parse(t.trim()).ok_or_else(bad)?),
        (Param::Numeric(t), x) if is_text(x) => Box::new(t.clone()),
        (Param::Numeric(t), &Type::FLOAT8) => Box::new(t.parse::<f64>().map_err(|_| bad())?),
        _ => return Err(bad()),
    })
}

fn is_text(t: &Type) -> bool {
    matches!(*t, Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN)
}

// ------------------------------------------------------------------ rows

/// One decoded value (no Python objects: built on the runtime's threads).
enum Cell {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(String),
    Ts(DateTime<Utc>),
    Naive(NaiveDateTime),
    Date(NaiveDate),
    Json(serde_json::Value),
    TextList(Vec<Option<String>>),
    IntList(Vec<Option<i64>>),
    /// exact decimal text (numeric columns with Postgres(..., numeric="decimal"))
    Decimal(String),
}

/// NUMERIC decoded from its binary form to f64 (enough for averages and prices shown in pages).
struct Numeric(f64);

impl<'a> FromSql<'a> for Numeric {
    fn from_sql(ty: &Type, raw: &'a [u8]) -> Result<Self, Box<dyn std::error::Error + Sync + Send>> {
        let t = NumericText::from_sql(ty, raw)?;
        if t.0 == "NaN" {
            return Ok(Numeric(f64::NAN));
        }
        // the float parser rounds the exact decimal text once: the nearest f64
        Ok(Numeric(t.0.parse().map_err(|e| format!("numeric {}: {e}", t.0))?))
    }
    fn accepts(ty: &Type) -> bool {
        *ty == Type::NUMERIC
    }
}

/// NUMERIC as exact decimal text, both ways: decoded from Postgres' binary form (base-10000
/// digit groups, weight, sign, display scale) and encoded back for parameters.
#[derive(Debug)]
struct NumericText(String);

impl NumericText {
    /// Plain decimal text ("-12.50", "3", ".5") -> canonical; None when it is not a number.
    fn parse(t: &str) -> Option<NumericText> {
        let (neg, body) = match t.strip_prefix('-') {
            Some(b) => (true, b),
            None => (false, t.strip_prefix('+').unwrap_or(t)),
        };
        if body.eq_ignore_ascii_case("nan") {
            return Some(NumericText("NaN".into()));
        }
        let (int, frac) = body.split_once('.').unwrap_or((body, ""));
        if (int.is_empty() && frac.is_empty()) || !int.bytes().chain(frac.bytes()).all(|b| b.is_ascii_digit()) {
            return None;
        }
        if int.len() + frac.len() > 1000 {
            return None;
        }
        let int = int.trim_start_matches('0');
        let int = if int.is_empty() { "0" } else { int };
        let zero = int == "0" && frac.bytes().all(|b| b == b'0');
        let sign = if neg && !zero { "-" } else { "" };
        Some(NumericText(if frac.is_empty() { format!("{sign}{int}") } else { format!("{sign}{int}.{frac}") }))
    }
}

impl<'a> FromSql<'a> for NumericText {
    fn from_sql(_: &Type, raw: &'a [u8]) -> Result<Self, Box<dyn std::error::Error + Sync + Send>> {
        if raw.len() < 8 {
            return Err("numeric: short value".into());
        }
        let rd = |i: usize| u16::from_be_bytes([raw[i], raw[i + 1]]);
        let ndigits = rd(0) as usize;
        if raw.len() < 8 + 2 * ndigits {
            return Err("numeric: short value".into());
        }
        let weight = rd(2) as i16 as i32;
        let sign = rd(4);
        let dscale = rd(6) as usize;
        match sign {
            0xC000 => return Ok(NumericText("NaN".into())),
            0xD000 => return Ok(NumericText("Infinity".into())),
            0xF000 => return Ok(NumericText("-Infinity".into())),
            _ => {}
        }
        let mut digits = String::with_capacity(4 * ndigits);
        for i in 0..ndigits {
            let _ = write!(digits, "{:04}", rd(8 + 2 * i));
        }
        // digits before the point: 4 * (weight + 1), padding with zeros on either side as needed
        let point = 4 * (weight + 1);
        let (int, frac) = if point <= 0 {
            (String::new(), format!("{}{digits}", "0".repeat((-point) as usize)))
        } else if point as usize >= digits.len() {
            (format!("{digits}{}", "0".repeat(point as usize - digits.len())), String::new())
        } else {
            (digits[..point as usize].to_owned(), digits[point as usize..].to_owned())
        };
        let int = int.trim_start_matches('0');
        let int = if int.is_empty() { "0" } else { int };
        // exactly `dscale` digits after the point, as Postgres shows them
        let mut frac = frac;
        frac.truncate(dscale);
        while frac.len() < dscale {
            frac.push('0');
        }
        let neg = sign == 0x4000 && (int != "0" || frac.bytes().any(|b| b != b'0'));
        let s = if neg { "-" } else { "" };
        Ok(NumericText(if frac.is_empty() { format!("{s}{int}") } else { format!("{s}{int}.{frac}") }))
    }
    fn accepts(ty: &Type) -> bool {
        *ty == Type::NUMERIC
    }
}

impl ToSql for NumericText {
    fn to_sql(&self, _: &Type, out: &mut BytesMut) -> Result<IsNull, Box<dyn std::error::Error + Sync + Send>> {
        let put = |out: &mut BytesMut, v: u16| out.extend_from_slice(&v.to_be_bytes());
        if self.0 == "NaN" {
            for v in [0u16, 0, 0xC000, 0] {
                put(out, v);
            }
            return Ok(IsNull::No);
        }
        let (neg, body) = match self.0.strip_prefix('-') {
            Some(b) => (true, b),
            None => (false, &self.0[..]),
        };
        let (int, frac) = body.split_once('.').unwrap_or((body, ""));
        let dscale = frac.len();
        // group digits by 4 around the decimal point
        let int_pad = (4 - int.len() % 4) % 4;
        let frac_pad = (4 - frac.len() % 4) % 4;
        let all = format!("{}{int}{frac}{}", "0".repeat(int_pad), "0".repeat(frac_pad));
        let mut groups: Vec<u16> = all.as_bytes().chunks(4).map(|c| std::str::from_utf8(c).unwrap().parse().unwrap()).collect();
        let mut weight = ((int.len() + int_pad) / 4) as i32 - 1;
        while groups.first() == Some(&0) {
            groups.remove(0);
            weight -= 1;
        }
        while groups.last() == Some(&0) {
            groups.pop();
        }
        if groups.is_empty() {
            weight = 0;
        }
        put(out, groups.len() as u16);
        put(out, weight as i16 as u16);
        put(out, if neg && !groups.is_empty() { 0x4000 } else { 0 });
        put(out, dscale as u16);
        for g in groups {
            put(out, g);
        }
        Ok(IsNull::No)
    }
    fn accepts(ty: &Type) -> bool {
        *ty == Type::NUMERIC
    }
    to_sql_checked!();
}

fn decode(row: &tokio_postgres::Row, i: usize, decimal: bool) -> Result<Cell, String> {
    let ty = row.columns()[i].type_();
    macro_rules! get {
        ($t:ty, $wrap:expr) => {
            row.try_get::<_, Option<$t>>(i).map_err(|e| e.to_string())?.map($wrap).unwrap_or(Cell::Null)
        };
    }
    Ok(match *ty {
        Type::BOOL => get!(bool, Cell::Bool),
        Type::INT2 => get!(i16, |v| Cell::Int(v as i64)),
        Type::INT4 => get!(i32, |v| Cell::Int(v as i64)),
        Type::INT8 => get!(i64, Cell::Int),
        Type::OID => get!(u32, |v| Cell::Int(v as i64)),
        Type::FLOAT4 => get!(f32, |v| Cell::Float(v as f64)),
        Type::FLOAT8 => get!(f64, Cell::Float),
        Type::NUMERIC if decimal => get!(NumericText, |n| Cell::Decimal(n.0)),
        Type::NUMERIC => get!(Numeric, |n| Cell::Float(n.0)),
        Type::VOID => Cell::Null, // functions that return nothing, e.g. SELECT pg_sleep(1)
        Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => get!(String, Cell::Text),
        Type::TIMESTAMPTZ => get!(DateTime<Utc>, Cell::Ts),
        Type::TIMESTAMP => get!(NaiveDateTime, Cell::Naive),
        Type::DATE => get!(NaiveDate, Cell::Date),
        Type::JSON | Type::JSONB => get!(serde_json::Value, Cell::Json),
        Type::TEXT_ARRAY | Type::VARCHAR_ARRAY => get!(Vec<Option<String>>, Cell::TextList),
        Type::INT4_ARRAY => get!(Vec<Option<i32>>, |v| Cell::IntList(v.into_iter().map(|x| x.map(i64::from)).collect())),
        Type::INT8_ARRAY => get!(Vec<Option<i64>>, Cell::IntList),
        _ => return Err(format!("column {:?}: Postgres type {ty} is not supported yet; cast it in SQL (e.g. ::text)", row.columns()[i].name())),
    })
}

struct Rows {
    names: Vec<String>,
    rows: Vec<Vec<Cell>>,
}

// ------------------------------------------------------------------ JSON (no Python)

fn write_ts(out: &mut Vec<u8>, d: &NaiveDateTime, z: bool) {
    let mut s = String::with_capacity(32);
    let _ = write!(s, "\"{:04}-{:02}-{:02}T{:02}:{:02}:{:02}", d.year(), d.month(), d.day(), d.hour(), d.minute(), d.second());
    let us = d.nanosecond() / 1000;
    if us != 0 {
        let _ = write!(s, ".{us:06}");
    }
    s.push_str(if z { "Z\"" } else { "\"" });
    out.extend_from_slice(s.as_bytes());
}

fn write_cell(out: &mut Vec<u8>, c: &Cell) {
    match c {
        Cell::Null => out.extend_from_slice(b"null"),
        Cell::Bool(b) => out.extend_from_slice(if *b { b"true" } else { b"false" }),
        Cell::Int(i) => out.extend_from_slice(i.to_string().as_bytes()),
        Cell::Float(f) if f.is_finite() => {
            let _ = serde_json::to_writer(&mut *out, f);
        }
        Cell::Float(_) => out.extend_from_slice(b"null"),
        // exact: the digits as Postgres has them (JSON numbers have no size limit)
        Cell::Decimal(d) if d.bytes().all(|b| b.is_ascii_digit() || b == b'.' || b == b'-') => out.extend_from_slice(d.as_bytes()),
        Cell::Decimal(_) => out.extend_from_slice(b"null"),
        Cell::Text(s) => {
            let _ = serde_json::to_writer(&mut *out, s);
        }
        Cell::Ts(d) => write_ts(out, &d.naive_utc(), true),
        Cell::Naive(d) => write_ts(out, d, false),
        Cell::Date(d) => out.extend_from_slice(format!("\"{:04}-{:02}-{:02}\"", d.year(), d.month(), d.day()).as_bytes()),
        Cell::Json(v) => {
            let _ = serde_json::to_writer(&mut *out, v);
        }
        Cell::TextList(v) => {
            let _ = serde_json::to_writer(&mut *out, v);
        }
        Cell::IntList(v) => {
            let _ = serde_json::to_writer(&mut *out, v);
        }
    }
}

fn write_row(out: &mut Vec<u8>, names: &[Vec<u8>], row: &[Cell]) {
    out.push(b'{');
    for (n, (name, c)) in names.iter().zip(row).enumerate() {
        if n > 0 {
            out.push(b',');
        }
        out.extend_from_slice(name);
        out.push(b':');
        write_cell(out, c);
    }
    out.push(b'}');
}

fn rows_json(r: &Rows, one: bool) -> Vec<u8> {
    let names: Vec<Vec<u8>> = r.names.iter().map(|n| serde_json::to_vec(n).unwrap()).collect();
    let mut out = Vec::with_capacity(64 + r.rows.len() * 128);
    if one {
        match r.rows.first() {
            Some(row) => write_row(&mut out, &names, row),
            None => out.extend_from_slice(b"null"),
        }
        return out;
    }
    out.push(b'[');
    for (n, row) in r.rows.iter().enumerate() {
        if n > 0 {
            out.push(b',');
        }
        write_row(&mut out, &names, row);
    }
    out.push(b']');
    out
}

// ------------------------------------------------------------------ Python values

fn cell_to_py<'py>(py: Python<'py>, c: &Cell) -> PyResult<Bound<'py, PyAny>> {
    Ok(match c {
        Cell::Null => py.None().into_bound(py),
        Cell::Bool(b) => PyBool::new(py, *b).to_owned().into_any(),
        Cell::Int(i) => i.into_pyobject(py)?.into_any(),
        Cell::Float(f) => PyFloat::new(py, *f).into_any(),
        Cell::Decimal(d) => py.import("decimal")?.getattr("Decimal")?.call1((d.as_str(),))?,
        Cell::Text(s) => PyString::new(py, s).into_any(),
        Cell::Ts(d) => {
            let n = d.naive_utc();
            let utc = PyTzInfo::utc(py)?;
            PyDateTime::new(py, n.year(), n.month() as u8, n.day() as u8, n.hour() as u8, n.minute() as u8,
                            n.second() as u8, n.nanosecond() / 1000, Some(&utc))?.into_any()
        }
        Cell::Naive(n) => PyDateTime::new(py, n.year(), n.month() as u8, n.day() as u8, n.hour() as u8,
                                          n.minute() as u8, n.second() as u8, n.nanosecond() / 1000, None)?.into_any(),
        Cell::Date(d) => PyDate::new(py, d.year(), d.month() as u8, d.day() as u8)?.into_any(),
        Cell::Json(v) => crate::json_to_py(py, v)?,
        Cell::TextList(v) => PyList::new(py, v)?.into_any(),
        Cell::IntList(v) => PyList::new(py, v)?.into_any(),
    })
}

fn row_dict<'py>(py: Python<'py>, names: &[Bound<'py, PyString>], row: &[Cell]) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    for (name, c) in names.iter().zip(row) {
        d.set_item(name, cell_to_py(py, c)?)?;
    }
    Ok(d)
}

// ------------------------------------------------------------------ queries

#[allow(dead_code)] // the default: a list of dicts
const FETCH: u8 = 0;
const FETCHROW: u8 = 1;
const FETCHVAL: u8 = 2;
const EXECUTE: u8 = 3;
const FETCH_JSON: u8 = 4;
const FETCHROW_JSON: u8 = 5;
/// one statement, many rows of parameters: sent pipelined on one connection, in one transaction
const EXECUTEMANY: u8 = 6;

enum Outcome {
    Rows(Rows),
    Json(Vec<u8>),
    Count(u64),
}

/// Why a query failed: `unavailable` means the database could not be reached (Python raises
/// `DatabaseUnavailable`, a 503) rather than a problem with the query itself.
struct Fail {
    msg: String,
    unavailable: bool,
}

impl From<String> for Fail {
    fn from(msg: String) -> Self {
        Fail { msg, unavailable: false }
    }
}

fn query_fail(e: &tokio_postgres::Error) -> Fail {
    // closed connection, or SQLSTATE class 08 (connection) / 57 (shutdown, crash recovery)
    let unavailable = e.is_closed()
        || e.as_db_error().is_some_and(|d| matches!(&d.code().code()[..2], "08" | "57"))
        || (e.as_db_error().is_none() && e.to_string().contains("connection"));
    Fail { msg: pg_error(e), unavailable }
}

async fn get_client(pool: &Pool) -> Result<deadpool_postgres::Client, Fail> {
    match pool.get().await {
        Ok(c) => Ok(c),
        // a new connection failed (server restarting, many connects at once): one more try,
        // safe because nothing was sent yet
        Err(deadpool_postgres::PoolError::Backend(_)) | Err(deadpool_postgres::PoolError::PostCreateHook(_)) => {
            tokio::time::sleep(std::time::Duration::from_millis(100)).await;
            pool.get().await.map_err(|e| connect_fail(&e))
        }
        Err(e) => Err(connect_fail(&e)),
    }
}

/// tokio-postgres says only "error performing TLS handshake" or "db error": the reason (a wrong
/// certificate, a wrong password) is in what caused it.
fn connect_fail(e: &deadpool_postgres::PoolError) -> Fail {
    let mut msg = match e {
        deadpool_postgres::PoolError::Backend(e) => format!("Postgres connection: {}", pg_error(e)),
        e => format!("Postgres connection: {e}"),
    };
    let mut cause = std::error::Error::source(e);
    while let Some(c) = cause {
        let text = c.to_string();
        if text != "db error" && !msg.contains(&text) {
            let _ = write!(msg, ": {text}");
        }
        cause = c.source();
    }
    Fail { msg, unavailable: true }
}

/// A connection taken out of the pool for a transaction (`async with db.transaction()`): every
/// query of the transaction runs on it, then `pg_release` gives it back.
#[pyclass(frozen, module = "salama.salama_core")]
pub struct PgConn {
    client: Arc<tokio::sync::Mutex<Option<deadpool_postgres::Object>>>,
}

/// Where a query runs: any pooled connection, or the connection of a transaction.
enum Target {
    Pool(Pool),
    Conn(Arc<tokio::sync::Mutex<Option<deadpool_postgres::Object>>>),
}

/// What came back from the server, before decoding (done after the connection is free again).
enum Raw {
    Count(u64),
    Rows(Vec<tokio_postgres::Row>, Vec<String>),
}

async fn run(target: Target, sql: String, params: Vec<Vec<Param>>, mode: u8, decimal: bool) -> Result<Outcome, Fail> {
    let raw = match target {
        Target::Pool(pool) => {
            let client = get_client(&pool).await?;
            run_on(&client, &sql, &params, mode, true).await?
        }
        Target::Conn(conn) => {
            let guard = conn.lock().await;
            let client = guard.as_ref().ok_or_else(|| Fail::from("the transaction is over".to_owned()))?;
            run_on(client, &sql, &params, mode, false).await?
        }
    };
    let (rows, names) = match raw {
        Raw::Count(n) => return Ok(Outcome::Count(n)),
        Raw::Rows(rows, names) => (rows, names),
    };
    let take = if matches!(mode, FETCHROW | FETCHVAL | FETCHROW_JSON) { rows.len().min(1) } else { rows.len() };
    let mut out = Vec::with_capacity(take);
    for row in rows.iter().take(take) {
        let cols = if mode == FETCHVAL { 1.min(row.len()) } else { row.len() };
        out.push((0..cols).map(|i| decode(row, i, decimal)).collect::<Result<Vec<_>, _>>()?);
    }
    let r = Rows { names, rows: out };
    Ok(match mode {
        FETCH_JSON => Outcome::Json(rows_json(&r, false)),
        FETCHROW_JSON => Outcome::Json(rows_json(&r, true)),
        _ => Outcome::Rows(r),
    })
}

fn bind_row(params: &[Param], stmt: &tokio_postgres::Statement) -> Result<Vec<Boxed>, Fail> {
    if stmt.params().len() != params.len() {
        return Err(format!("the query has {} parameters but {} values were given", stmt.params().len(), params.len()).into());
    }
    Ok(params.iter().zip(stmt.params()).map(|(p, t)| bind(p, t)).collect::<Result<_, _>>()?)
}

/// `own_transaction`: EXECUTEMANY on a pooled connection wraps its rows in BEGIN/COMMIT itself
/// (inside `db.transaction()` the caller's transaction already covers them).
async fn run_on(client: &deadpool_postgres::Client, sql: &str, params: &[Vec<Param>], mode: u8, own_transaction: bool) -> Result<Raw, Fail> {
    let stmt = client.prepare_cached(sql).await.map_err(|e| query_fail(&e))?;
    if mode == EXECUTEMANY {
        let bound: Vec<Vec<Boxed>> = params.iter().map(|row| bind_row(row, &stmt)).collect::<Result<_, _>>()?;
        let refs: Vec<Vec<&(dyn ToSql + Sync)>> =
            bound.iter().map(|row| row.iter().map(|b| b.as_ref() as &(dyn ToSql + Sync)).collect()).collect();
        if own_transaction {
            client.batch_execute("BEGIN").await.map_err(|e| query_fail(&e))?;
        }
        // every execute is sent before the first answer comes back: one round trip in all
        let done = futures_util::future::try_join_all(refs.iter().map(|r| client.execute(&stmt, r))).await;
        return match done {
            Ok(counts) => {
                if own_transaction {
                    client.batch_execute("COMMIT").await.map_err(|e| query_fail(&e))?;
                }
                Ok(Raw::Count(counts.iter().sum()))
            }
            Err(e) => {
                if own_transaction {
                    let _ = client.batch_execute("ROLLBACK").await;
                }
                Err(query_fail(&e))
            }
        };
    }
    let one = params.first().map(|v| &v[..]).unwrap_or(&[]);
    let bound = bind_row(one, &stmt)?;
    let refs: Vec<&(dyn ToSql + Sync)> = bound.iter().map(|b| b.as_ref() as &(dyn ToSql + Sync)).collect();
    if mode == EXECUTE {
        return client.execute(&stmt, &refs).await.map(Raw::Count).map_err(|e| query_fail(&e));
    }
    let rows = client.query(&stmt, &refs).await.map_err(|e| query_fail(&e))?;
    Ok(Raw::Rows(rows, stmt.columns().iter().map(|c| c.name().to_owned()).collect()))
}

/// pg_acquire(pool, loop, future, resolve): take a connection out of the pool for a transaction;
/// the future gets a PgConn.
#[pyfunction]
pub fn pg_acquire(pool: &Bound<'_, PgPool>, event_loop: Py<PyAny>, future: Py<PyAny>, resolve: Py<PyAny>) -> PyResult<()> {
    let pool = pool.get().pool.clone();
    let job = Arc::new((event_loop, future, resolve));
    RUNTIME.spawn(async move {
        let got = get_client(&pool).await;
        Python::attach(move |py| {
            let (event_loop, future, resolve) = &*job;
            let (ok, value): (u8, PyResult<Bound<'_, PyAny>>) = match got {
                Ok(c) => (1, Bound::new(py, PgConn { client: Arc::new(tokio::sync::Mutex::new(Some(c))) }).map(|b| b.into_any())),
                Err(f) => (2, f.msg.into_pyobject(py).map(|v| v.into_any()).map_err(Into::into)),
            };
            let (ok, value) = match value {
                Ok(v) => (ok, v),
                Err(e) => (0, e.into_value(py).into_bound(py).into_any()),
            };
            let _ = event_loop.bind(py).call_method1("call_soon_threadsafe", (resolve.bind(py), future.bind(py), ok, value));
            drop(job);
        });
    });
    Ok(())
}

/// pg_release(conn, discard): give the connection back to the pool, or close it (`discard`) when
/// its state is unknown (a ROLLBACK that failed, a cancelled transaction).
#[pyfunction]
#[pyo3(signature = (conn, discard = false))]
pub fn pg_release(conn: &Bound<'_, PgConn>, discard: bool) {
    let client = conn.get().client.clone();
    RUNTIME.spawn(async move {
        if let Some(c) = client.lock().await.take() {
            if discard {
                drop(deadpool_postgres::Object::take(c)); // out of the pool, then closed
            }
        }
    });
}

fn pg_error(e: &tokio_postgres::Error) -> String {
    match e.as_db_error() {
        Some(db) => format!("{} (SQLSTATE {})", db.message(), db.code().code()),
        None => e.to_string(),
    }
}

/// pg_query(pool, mode, sql, args, loop, future, resolve): run the query on the Postgres runtime,
/// then `loop.call_soon_threadsafe(resolve, future, ok, value)`.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature = (pool, mode, sql, args, event_loop, future, resolve, conn = None))]
pub fn pg_query(
    pool: &Bound<'_, PgPool>,
    mode: u8,
    sql: String,
    args: &Bound<'_, PyTuple>,
    event_loop: Py<PyAny>,
    future: Py<PyAny>,
    resolve: Py<PyAny>,
    conn: Option<&Bound<'_, PgConn>>,
) -> PyResult<()> {
    if mode > EXECUTEMANY {
        return Err(PyValueError::new_err("unknown query mode"));
    }
    let params: Vec<Vec<Param>> = if mode == EXECUTEMANY {
        // args = (rows,): an iterable of parameter sequences
        let rows = args.get_item(0)?;
        rows.try_iter()?
            .map(|row| row?.try_iter()?.map(|a| param_from_py(&a?)).collect::<PyResult<Vec<_>>>())
            .collect::<PyResult<_>>()?
    } else {
        vec![args.iter().map(|a| param_from_py(&a)).collect::<PyResult<Vec<_>>>()?]
    };
    let decimal = pool.get().decimal;
    let target = match conn {
        Some(c) => Target::Conn(c.get().client.clone()),
        None => Target::Pool(pool.get().pool.clone()),
    };
    let job = Arc::new((event_loop, future, resolve));
    RUNTIME.spawn(async move {
        let outcome = run(target, sql, params, mode, decimal).await;
        Python::attach(move |py| {
            let (event_loop, future, resolve) = &*job;
            // ok: 1 = result, 0 = exception, 2 = database unavailable (message)
            let (ok, value): (u8, PyResult<Bound<'_, PyAny>>) = match outcome {
                Ok(Outcome::Json(b)) => (1, Ok(PyBytes::new(py, &b).into_any())),
                Ok(Outcome::Count(n)) => (1, n.into_pyobject(py).map(|v| v.into_any()).map_err(Into::into)),
                Ok(Outcome::Rows(r)) => (1, rows_to_py(py, &r, mode)),
                Err(f) if f.unavailable => (2, f.msg.into_pyobject(py).map(|v| v.into_any()).map_err(Into::into)),
                Err(f) => (0, Ok(PyRuntimeError::new_err(f.msg).into_value(py).into_bound(py).into_any())),
            };
            let (ok, value) = match value {
                Ok(v) => (ok, v),
                Err(e) => (0, e.into_value(py).into_bound(py).into_any()),
            };
            // the loop may be closed already (shutdown): nothing to tell then
            let _ = event_loop.bind(py).call_method1("call_soon_threadsafe", (resolve.bind(py), future.bind(py), ok, value));
            drop(job); // release the loop/future references while attached
        });
    });
    Ok(())
}

fn rows_to_py<'py>(py: Python<'py>, r: &Rows, mode: u8) -> PyResult<Bound<'py, PyAny>> {
    match mode {
        FETCHVAL => match r.rows.first().and_then(|row| row.first()) {
            Some(c) => cell_to_py(py, c),
            None => Ok(py.None().into_bound(py)),
        },
        _ => {
            let names: Vec<Bound<'py, PyString>> = r.names.iter().map(|n| PyString::intern(py, n)).collect();
            if mode == FETCHROW {
                return match r.rows.first() {
                    Some(row) => Ok(row_dict(py, &names, row)?.into_any()),
                    None => Ok(py.None().into_bound(py)),
                };
            }
            let l = PyList::empty(py);
            for row in &r.rows {
                l.append(row_dict(py, &names, row)?)?;
            }
            Ok(l.into_any())
        }
    }
}
