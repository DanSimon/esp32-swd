//! The current monitor's latest reading, shared between the binary's monitor task
//! (which publishes each result) and the `DAP_Vendor4` command (which reports it).
//! Without the `current-monitor` feature nothing publishes, and the snapshot always
//! says the build has no monitor.

#[cfg(feature = "current-monitor")]
use core::cell::RefCell;

#[cfg(feature = "current-monitor")]
use critical_section::Mutex;
#[cfg(feature = "current-monitor")]
use embassy_time::Instant;

/// One reading from the current-sense chip.
#[derive(Clone, Copy, Default)]
pub struct Reading {
    /// Bus voltage, mV.
    pub bus_voltage_mv: f32,
    /// Current into the target, mA.
    pub current_ma: f32,
    /// Power, mW.
    pub power_mw: f32,
}

/// The monitor as the host sees it.
#[derive(Clone, Copy)]
pub enum Monitor {
    /// The build has no current monitor.
    None,
    /// Built in, but the chip hasn't answered yet or has stopped.
    NotAnswering,
    /// The latest reading, taken `age_ms` ago.
    Reading { reading: Reading, age_ms: u32 },
}

/// What `snapshot()` returns: the monitor's state and how many readings it has taken.
#[derive(Clone, Copy)]
pub struct Snapshot {
    pub monitor: Monitor,
    /// Readings taken since boot; wraps.
    pub count: u32,
}

/// The stored state: the latest reading and when it was taken, if the chip is
/// answering, and the count of readings so far.
#[cfg(feature = "current-monitor")]
struct State {
    latest: Option<(Reading, Instant)>,
    count: u32,
}

#[cfg(feature = "current-monitor")]
static STATE: Mutex<RefCell<State>> = Mutex::new(RefCell::new(State {
    latest: None,
    count: 0,
}));

/// Record the monitor's latest result: `Some` after a good reading, `None` when the
/// chip is missing or a read failed (the last reading is then withdrawn).
#[cfg(feature = "current-monitor")]
pub fn publish(reading: Option<Reading>) {
    let now = Instant::now();
    critical_section::with(|cs| {
        let mut s = STATE.borrow_ref_mut(cs);
        match reading {
            Some(r) => {
                s.latest = Some((r, now));
                s.count = s.count.wrapping_add(1);
            }
            None => s.latest = None,
        }
    });
}

/// The monitor's state right now. Never touches the I²C bus.
pub fn snapshot() -> Snapshot {
    #[cfg(feature = "current-monitor")]
    {
        let (latest, count) = critical_section::with(|cs| {
            let s = STATE.borrow_ref(cs);
            (s.latest, s.count)
        });
        let monitor = match latest {
            Some((reading, at)) => Monitor::Reading {
                reading,
                age_ms: u32::try_from(at.elapsed().as_millis()).unwrap_or(u32::MAX),
            },
            None => Monitor::NotAnswering,
        };
        Snapshot { monitor, count }
    }
    #[cfg(not(feature = "current-monitor"))]
    Snapshot {
        monitor: Monitor::None,
        count: 0,
    }
}
