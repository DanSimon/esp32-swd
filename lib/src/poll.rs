//! Background poll task: periodically probes each session's port for a target and
//! tracks what it finds for that port's status LED and `DAP_Vendor3`, staying off any
//! port whose polling is off (`DAP_Vendor5`) or whose host has an active CMSIS-DAP
//! session.  Detection is a DPIDR read, after selecting a known multidrop DP if no
//! other answers: the poll never requests DP power-up or touches any other DP or AP
//! register.

use embassy_sync::blocking_mutex::raw::NoopRawMutex;
use embassy_sync::mutex::Mutex;
use embassy_time::{Duration, Timer};

use crate::dap::{PortSession, Probe, SESSIONS, Target, adiv5};
use crate::led::{ProbeState, set_state};

/// TARGETSEL values the poll tries, in order, when no DP answers a line reset: a
/// multidrop DP stays deselected from power-up until something selects it, so it
/// can't otherwise be seen. Core 0 of the RP2040.
const MULTIDROP_TARGETS: [u32; 1] = [0x0100_2927];

/// Every 100 ms, poll each session's port in turn, taking the probe lock once per
/// port like a command does, so the polls only ever run between commands.
pub async fn poll_task(probe: &'static Mutex<NoopRawMutex, Probe>) {
    loop {
        Timer::after(Duration::from_millis(100)).await;
        for i in 0..SESSIONS {
            poll_session(&mut *probe.lock().await, i);
        }
        let probe = probe.lock().await;
        for (i, session) in probe.sessions.iter().enumerate() {
            let port = probe.session_port(i);
            set_state(port, led_state(session, probe.wire.ports.polled(port)));
        }
    }
}

/// What a session's port LED shows: what the poll found on it, or with polling off,
/// only whether a host session is open.
fn led_state(session: &PortSession, polled: bool) -> ProbeState {
    match (polled, session.target) {
        (false, _) if session.connected => ProbeState::Connected,
        (false, _) => ProbeState::Off,
        (true, Target::Present(_)) => ProbeState::Connected,
        (true, _) => ProbeState::Idle,
    }
}

/// Look for a target on session `i`'s port, unless its polling is off or its host has
/// a session open.
fn poll_session(probe: &mut Probe, i: usize) {
    // Checked before `bind`, so a port with polling off isn't even routed to.
    if !probe.wire.ports.polled(probe.session_port(i)) {
        probe.sessions[i].target = Target::Unknown;
        return;
    }
    // While a host session is active (DAP_Connect .. DAP_Disconnect), stay off the
    // port entirely: our own TARGETSEL would switch a multidrop DP (e.g. RP2040) away
    // from the one the host selected, and even a bare DPIDR probe is traffic the host
    // didn't schedule.
    if probe.sessions[i].connected {
        return;
    }
    let (session, wire) = probe.bind(i);
    let adiv5 = &mut wire.adiv5;
    // A target already seen is still in SWD mode, so a bare DPIDR read checks it's
    // there; otherwise switch a newly attached one out of JTAG first.
    if !matches!(session.target, Target::Present(_)) {
        adiv5.swd.jtag_to_swd();
    }
    let mut dpidr = adiv5.dp_read(adiv5::dp::DPIDR);
    // A selected multidrop DP stays selected through line resets, so once one is
    // found the plain read above keeps finding it.
    for targetsel in MULTIDROP_TARGETS {
        if dpidr.is_ok() {
            break;
        }
        adiv5.swd.select_multidrop(targetsel);
        dpidr = adiv5.dp_read(adiv5::dp::DPIDR);
    }
    session.target = match dpidr {
        Ok(dpidr) => Target::Present(dpidr),
        Err(_) => Target::Absent,
    };
}
