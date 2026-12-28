//! Lets short `def` handlers run on the runtime's own threads without risking the others.
//!
//! `block_in_place` around every handler is safe but costs two thread switches per request, more
//! than most handlers take. Running them in place is free, until one blocks: its thread then
//! serves nobody, and tokio does not notice (the thread that waits for the network may be that one).
//!
//! So, like Go's `sysmon`: handlers that are fast on average run in place, and a watchdog looks at
//! how long each has been running. The runtime has one worker more than asked for, which normally
//! sleeps (`plug`). When a handler is stuck, the watchdog lets that worker go, and it takes over
//! everything the stuck one was serving. Until the handler is back, all others use `block_in_place`.

use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering::*};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

/// A handler running in place for longer than this is stuck.
const STUCK_NS: u64 = 1_000_000;
/// The same while the spare worker is still awake. Two workers delay each other (one waits for the GIL
/// or a CPU), which must not count as stuck: it would keep the spare awake, and so go on for ever.
const STUCK_AWAKE_NS: u64 = 10_000_000;
const TICK: Duration = Duration::from_millis(1);
/// The switches of `block_in_place` take 15-20 us and win nothing for a handler that only computes:
/// it needs the CPU (and the GIL) either way. Up to this time per call, on average, its thread's
/// other connections can wait. Lower where waiting cannot be told from computing (WAIT_LIMIT_NS).
const LIMIT_NS: u64 = if cfg!(unix) { 500_000 } else { 40_000 };
/// A handler that waits longer than this on average (a blocking client) gains from the switches:
/// others compute meanwhile. Only measured on Unix, hence the lower limit elsewhere.
const WAIT_LIMIT_NS: u64 = 15_000;
/// One in so many calls has its waiting measured (reading the CPU clock is a system call).
const SAMPLE: u32 = 8;

/// The spare worker's sleep is cut short this often: a task that had yielded on it when it fell asleep
/// is in a list of that thread that nobody else can reach, and must not wait for longer than this.
const RENEW: Duration = Duration::from_millis(500);

/// ticks without any call in place until the watchdog sleeps
const IDLE_TICKS: u32 = 20;

/// The smoothed time of one route's handler, and how much of it is waiting. Starts as "slow": the
/// first calls use `block_in_place`.
pub struct Cost {
    total: AtomicU64,
    waiting: AtomicU64,
}

/// Measures one call; made once the GIL is held, so that waiting for it does not count.
pub struct Timer {
    start: Instant,
    cpu: Option<u64>,
}

impl Timer {
    pub fn start() -> Timer {
        thread_local! {
            static CALLS: std::cell::Cell<u32> = const { std::cell::Cell::new(0) };
        }
        let n = CALLS.replace(CALLS.get().wrapping_add(1));
        Timer { cpu: if n % SAMPLE == 0 { thread_cpu_ns() } else { None }, start: Instant::now() }
    }
}

#[cfg(unix)]
fn thread_cpu_ns() -> Option<u64> {
    let mut t = libc::timespec { tv_sec: 0, tv_nsec: 0 };
    // SAFETY: writes to `t` only
    let ok = unsafe { libc::clock_gettime(libc::CLOCK_THREAD_CPUTIME_ID, &mut t) } == 0;
    ok.then_some(t.tv_sec as u64 * 1_000_000_000 + t.tv_nsec as u64)
}

#[cfg(not(unix))]
fn thread_cpu_ns() -> Option<u64> {
    None // Windows counts in steps of 15 ms
}

impl Cost {
    pub fn new() -> Cost {
        Cost { total: AtomicU64::new(LIMIT_NS * 2), waiting: AtomicU64::new(0) }
    }

    /// One slow call is enough to go back to `block_in_place`, for about 45 fast calls or more.
    pub fn record(&self, t: Timer) {
        let ns = t.start.elapsed().as_nanos() as u64;
        let old = self.total.load(Relaxed);
        let new = old - old / 64 + ns / 64;
        self.total.store(if ns > STUCK_NS { new.max(LIMIT_NS * 2) } else { new }, Relaxed);
        if let (Some(before), Some(after)) = (t.cpu, thread_cpu_ns()) {
            // capped: now and then the system stops a thread for milliseconds, which says nothing about the handler
            let wait = ns.saturating_sub(after - before).min(200_000);
            let old = self.waiting.load(Relaxed);
            self.waiting.store(old - old / 16 + wait / 16, Relaxed);
        }
    }

    fn fast(&self) -> bool {
        self.total.load(Relaxed) < LIMIT_NS && self.waiting.load(Relaxed) < WAIT_LIMIT_NS
    }
}

/// Back to the end of this worker's queue: returns once all that was in it has run.
async fn lap() {
    let mut queued = false;
    std::future::poll_fn(|cx| {
        if queued {
            return std::task::Poll::Ready(());
        }
        queued = true;
        cx.waker().wake_by_ref();
        std::task::Poll::Pending
    })
    .await
}

/// A lap that takes less than this found the queue empty (a request takes several us).
const LAP: Duration = Duration::from_micros(if cfg!(debug_assertions) { 20 } else { 2 });

/// how long the spare worker sleeps between two laps while its queue is not empty yet
const NAP: Duration = Duration::from_millis(1);

/// When the worker thread that owns it began a call in place, in ns since `Watch::epoch` (0: none).
#[repr(align(128))]
struct Slot(AtomicU64);

/// The task that keeps the spare worker asleep. Numbered: one that is let go must go even if the
/// next is made before it wakes up, or two workers would sleep.
struct Plug {
    numbers: Mutex<PlugNumbers>,
    wake: Condvar,
}

struct PlugNumbers {
    made: u64,
    started: u64,
    let_go: u64,
}

pub struct Watch {
    epoch: Instant,
    slots: Vec<Slot>,
    /// some handler is stuck: nobody else may run in place
    stuck: AtomicBool,
    asleep: AtomicBool,
    stop: AtomicBool,
    thread: Mutex<Option<std::thread::JoinHandle<()>>>,
    plug: Plug,
}

/// A thread's number among those that run something in place, given back when the thread ends:
/// threads of the runtime come and go (`block_in_place` replaces them).
struct SlotNumber(usize);

/// numbers handed out so far, and those given back
static NUMBERS: AtomicUsize = AtomicUsize::new(0);
static FREE: Mutex<Vec<usize>> = Mutex::new(Vec::new());

impl SlotNumber {
    fn take() -> SlotNumber {
        let free = FREE.lock().unwrap().pop();
        SlotNumber(free.unwrap_or_else(|| NUMBERS.fetch_add(1, SeqCst)))
    }
}

impl Drop for SlotNumber {
    fn drop(&mut self) {
        FREE.lock().unwrap().push(self.0);
    }
}

thread_local! {
    static SLOT: SlotNumber = SlotNumber::take();
}

/// Threads with a higher number (more than this at the same time) use `block_in_place`.
const SLOTS: usize = 1024;

/// Clears the slot also when the handler panics; else it would look stuck for ever.
struct Running<'a>(&'a Slot);

impl Drop for Running<'_> {
    fn drop(&mut self) {
        self.0.0.store(0, Release);
    }
}

impl Watch {
    pub fn new() -> Arc<Watch> {
        Arc::new(Watch {
            epoch: Instant::now(),
            slots: (0..SLOTS).map(|_| Slot(AtomicU64::new(0))).collect(),
            stuck: AtomicBool::new(false),
            asleep: AtomicBool::new(false),
            stop: AtomicBool::new(false),
            thread: Mutex::new(None),
            plug: Plug { numbers: Mutex::new(PlugNumbers { made: 0, started: 0, let_go: 0 }), wake: Condvar::new() },
        })
    }

    fn now(&self) -> u64 {
        self.epoch.elapsed().as_nanos() as u64 | 1
    }

    /// Run `f`, which may call Python, on this worker thread: in place when `cost` says it is fast.
    pub fn run<R>(&self, cost: &Cost, f: impl FnOnce() -> R) -> R {
        if !cost.fast() || self.stuck.load(Relaxed) {
            return tokio::task::block_in_place(f);
        }
        let Some(slot) = self.slots.get(SLOT.with(|s| s.0)) else {
            return tokio::task::block_in_place(f);
        };
        // SeqCst with the watchdog's `asleep = true; look at the slots`: one of the two sees the other
        slot.0.store(self.now(), SeqCst);
        let _running = Running(slot);
        if self.asleep.load(SeqCst) && self.asleep.swap(false, SeqCst) {
            if let Some(t) = &*self.thread.lock().unwrap() {
                t.thread().unpark();
            }
        }
        f()
    }

    /// The slots that some thread has used.
    fn used(&self) -> &[Slot] {
        &self.slots[..NUMBERS.load(SeqCst).min(SLOTS)]
    }

    /// Start the watchdog and put the extra worker of `rt` to sleep.
    pub fn start(self: &Arc<Watch>, rt: tokio::runtime::Handle) -> std::io::Result<()> {
        self.spawn_plug(&rt);
        let me = self.clone();
        let t = std::thread::Builder::new().name("salama-watch".into()).spawn(move || me.watch(rt))?;
        *self.thread.lock().unwrap() = Some(t);
        Ok(())
    }

    fn spawn_plug(self: &Arc<Watch>, rt: &tokio::runtime::Handle) {
        let mine = {
            let mut n = self.plug.numbers.lock().unwrap();
            n.made += 1;
            n.made
        };
        let me = self.clone();
        rt.spawn(async move {
            // This blocks its worker on purpose: it is the spare one. First the worker must have nothing
            // left to do, since the others only steal from it once they run out of work, and cannot take
            // tasks that have yielded on it (the first line wakes those; what yields after it: see RENEW)
            // or the one in its LIFO slot (a new task moves it to the queue).
            tokio::task::yield_now().await;
            let mut quick = 0;
            while quick < 2 {
                let t = Instant::now();
                lap().await;
                if t.elapsed() < LAP {
                    quick += 1;
                    continue;
                }
                // On a busy server there is always more. Asleep most of the time, this worker gets less and
                // less of it, and what is in its queue waits for a nap only.
                quick = 0;
                let n = me.plug.numbers.lock().unwrap();
                if n.let_go >= mine {
                    break;
                }
                drop(me.plug.wake.wait_timeout(n, NAP).unwrap());
            }
            tokio::spawn(async {});
            let mut n = me.plug.numbers.lock().unwrap();
            n.started = n.started.max(mine);
            while n.let_go < mine {
                n = me.plug.wake.wait(n).unwrap();
            }
        });
    }

    fn unplug(&self) {
        {
            let mut n = self.plug.numbers.lock().unwrap();
            n.let_go = n.made;
        }
        self.plug.wake.notify_all();
    }

    /// Before the runtime is shut down.
    pub fn stop(&self) {
        self.stop.store(true, SeqCst);
        let t = self.thread.lock().unwrap().take();
        if let Some(t) = t {
            t.thread().unpark();
            let _ = t.join();
        }
        self.unplug();
    }

    fn watch(self: Arc<Watch>, rt: tokio::runtime::Handle) {
        let mut idle = 0;
        let mut nudged = 0; // the last plug after which the other workers were woken
        let mut renewed = Instant::now();
        while !self.stop.load(SeqCst) {
            std::thread::sleep(TICK);
            let now = self.now();
            let limit = {
                let n = self.plug.numbers.lock().unwrap();
                if n.started < n.made { STUCK_AWAKE_NS } else { STUCK_NS }
            };
            let (mut busy, mut stuck) = (false, false);
            for s in self.used() {
                let t = s.0.load(SeqCst);
                busy |= t != 0;
                stuck |= t != 0 && now.saturating_sub(t) > limit;
            }
            match (stuck, self.stuck.load(Relaxed)) {
                (true, false) => {
                    self.stuck.store(true, SeqCst); // first, so that the spare worker cannot get stuck too
                    self.unplug();
                }
                (false, true) => {
                    self.spawn_plug(&rt);
                    renewed = Instant::now();
                    self.stuck.store(false, SeqCst);
                }
                (false, false) if renewed.elapsed() >= RENEW => {
                    self.unplug();
                    self.spawn_plug(&rt);
                    renewed = Instant::now();
                }
                _ => {}
            }
            let (made, started) = {
                let n = self.plug.numbers.lock().unwrap();
                (n.made, n.started)
            };
            if started > nudged {
                // The plug may have started on the worker that was watching the network, or that had
                // more to do, while the others slept: a task from outside wakes one to take over.
                nudged = started;
                rt.spawn(async {});
            }
            idle = if busy || nudged < made { 0 } else { idle + 1 };
            if idle > IDLE_TICKS {
                self.asleep.store(true, SeqCst);
                let quiet = self.used().iter().all(|s| s.0.load(SeqCst) == 0);
                while quiet && self.asleep.load(SeqCst) && !self.stop.load(SeqCst) && renewed.elapsed() < RENEW {
                    std::thread::park_timeout(RENEW.saturating_sub(renewed.elapsed()));
                }
                // woken by a call: watch for a while; by the time: only renew, and sleep again
                idle = if self.asleep.swap(false, SeqCst) { IDLE_TICKS } else { 0 };
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slot_numbers_are_used_again() {
        for _ in 0..3 * SLOTS {
            let n = std::thread::spawn(|| SLOT.with(|s| s.0)).join().unwrap();
            assert!(n < SLOTS);
        }
    }

    #[test]
    fn a_panic_clears_the_slot() {
        let (watch, cost) = (Watch::new(), Cost::new());
        cost.total.store(0, Relaxed); // fast
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            watch.run(&cost, || {
                assert!(watch.used().iter().any(|s| s.0.load(SeqCst) != 0));
                panic!("expected in this test")
            })
        }));
        assert!(r.is_err());
        assert!(watch.slots.iter().all(|s| s.0.load(SeqCst) == 0));
    }

    /// What waits in the LIFO slot or the list of yielded tasks of the worker that the plug puts to
    /// sleep must still run.
    #[test]
    fn a_plug_traps_no_task() {
        let rt = tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build().unwrap();
        let watch = Watch::new();
        watch.start(rt.handle().clone()).unwrap();
        let (send, receive) = std::sync::mpsc::channel();
        for _ in 0..5 {
            watch.unplug();
            let made = watch.plug.numbers.lock().unwrap().made;
            for _ in 0..8 {
                let (send, watch) = (send.clone(), watch.clone());
                rt.spawn(async move {
                    // yielding all the time until the plug is in
                    while watch.plug.numbers.lock().unwrap().started <= made {
                        tokio::task::yield_now().await;
                    }
                    send.send(()).unwrap();
                });
            }
            watch.spawn_plug(rt.handle());
            for _ in 0..8 {
                let r = receive.recv_timeout(Duration::from_secs(5));
                if r.is_err() {
                    watch.unplug(); // or dropping the runtime would wait for ever
                }
                r.expect("a task was trapped");
            }
        }
        watch.stop();
    }
}
