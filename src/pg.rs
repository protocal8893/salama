//! `veloapi.Postgres`: a Postgres pool in Rust (tokio-postgres + deadpool), shared by every thread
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
use tokio_postgres::NoTls;

static RUNTIME: LazyLock<tokio::runtime::Runtime> = LazyLock::new(|| {
    // VELO_PG_THREADS, default half the CPUs (at least 2): they decode rows and build results
    let cpus = std::thread::available_parallelism().map(|n| n.get()).unwrap_or(2);
    let threads = std::env::var("VELO_PG_THREADS").ok().and_then(|v| v.parse().ok()).unwrap_or((cpus / 2).max(2));
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(threads)
        .thread_name("velo-pg")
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
        .expect("tokio runtime for veloapi.Postgres")
});

/// The pool behind one `veloapi.Postgres(url)`.
#[pyclass(frozen, module = "veloapi.velo_core")]
pub struct PgPool {
    pool: Pool,
}

#[pyfunction]
#[pyo3(signature = (url, max_size = 16))]
pub fn pg_pool(url: &str, max_size: usize) -> PyResult<PgPool> {
    let cfg: tokio_postgres::Config = url.parse().map_err(|e| PyValueError::new_err(format!("Postgres URL: {e}")))?;
    let mgr = Manager::from_config(cfg, NoTls, ManagerConfig { recycling_method: RecyclingMethod::Fast });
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
    Ok(PgPool { pool })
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
    let bad = || format!("parameter {p:?} does not fit a Postgres {ty}");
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
}

/// NUMERIC decoded from its binary form to f64 (enough for averages and prices shown in pages).
struct Numeric(f64);

impl<'a> FromSql<'a> for Numeric {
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
        if sign == 0xC000 {
            return Ok(Numeric(f64::NAN));
        }
        // write the digits out as decimal text and let the float parser round once (exact nearest)
        let mut digits = String::with_capacity(4 * ndigits + 8);
        for i in 0..ndigits {
            let _ = write!(digits, "{:04}", rd(8 + 2 * i));
        }
        let point = 4 * (weight + 1); // digits before the decimal point
        let text = if ndigits == 0 {
            "0".to_owned()
        } else if point <= 0 {
            format!("0.{}{digits}", "0".repeat((-point) as usize))
        } else if point as usize >= digits.len() {
            format!("{digits}{}", "0".repeat(point as usize - digits.len()))
        } else {
            format!("{}.{}", &digits[..point as usize], &digits[point as usize..])
        };
        let v: f64 = text.parse().map_err(|e| format!("numeric {text}: {e}"))?;
        Ok(Numeric(if sign == 0x4000 { -v } else { v }))
    }
    fn accepts(ty: &Type) -> bool {
        *ty == Type::NUMERIC
    }
}

fn decode(row: &tokio_postgres::Row, i: usize) -> Result<Cell, String> {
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
        Type::NUMERIC => get!(Numeric, |n| Cell::Float(n.0)),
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
            pool.get().await.map_err(|e| Fail { msg: format!("Postgres connection: {e}"), unavailable: true })
        }
        Err(e) => Err(Fail { msg: format!("Postgres connection: {e}"), unavailable: true }),
    }
}

async fn run(pool: Pool, sql: String, params: Vec<Param>, mode: u8) -> Result<Outcome, Fail> {
    let client = get_client(&pool).await?;
    let stmt = client.prepare_cached(&sql).await.map_err(|e| query_fail(&e))?;
    if stmt.params().len() != params.len() {
        return Err(format!("the query has {} parameters but {} values were given", stmt.params().len(), params.len()).into());
    }
    let bound: Vec<Boxed> = params.iter().zip(stmt.params()).map(|(p, t)| bind(p, t)).collect::<Result<_, _>>()?;
    let refs: Vec<&(dyn ToSql + Sync)> = bound.iter().map(|b| b.as_ref() as &(dyn ToSql + Sync)).collect();
    if mode == EXECUTE {
        return client.execute(&stmt, &refs).await.map(Outcome::Count).map_err(|e| query_fail(&e));
    }
    let rows = client.query(&stmt, &refs).await.map_err(|e| query_fail(&e))?;
    drop(client); // back to the pool before the (possibly long) decoding
    let names = stmt.columns().iter().map(|c| c.name().to_owned()).collect();
    let take = if matches!(mode, FETCHROW | FETCHVAL | FETCHROW_JSON) { rows.len().min(1) } else { rows.len() };
    let mut out = Vec::with_capacity(take);
    for row in rows.iter().take(take) {
        let cols = if mode == FETCHVAL { 1.min(row.len()) } else { row.len() };
        out.push((0..cols).map(|i| decode(row, i)).collect::<Result<Vec<_>, _>>()?);
    }
    let r = Rows { names, rows: out };
    Ok(match mode {
        FETCH_JSON => Outcome::Json(rows_json(&r, false)),
        FETCHROW_JSON => Outcome::Json(rows_json(&r, true)),
        _ => Outcome::Rows(r),
    })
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
pub fn pg_query(
    pool: &Bound<'_, PgPool>,
    mode: u8,
    sql: String,
    args: &Bound<'_, PyTuple>,
    event_loop: Py<PyAny>,
    future: Py<PyAny>,
    resolve: Py<PyAny>,
) -> PyResult<()> {
    if mode > FETCHROW_JSON {
        return Err(PyValueError::new_err("unknown query mode"));
    }
    let params = args.iter().map(|a| param_from_py(&a)).collect::<PyResult<Vec<_>>>()?;
    let pool = pool.get().pool.clone();
    let job = Arc::new((event_loop, future, resolve));
    RUNTIME.spawn(async move {
        let outcome = run(pool, sql, params, mode).await;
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
