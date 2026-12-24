//! Background poll: looks for a target on each session's port, for its status LED and
//! `DAP_Vendor3`. It skips a port whose polling is off (`DAP_Vendor5`) or whose host has
//! a session open, and reads only DPIDR (after selecting a known multidrop DP if no other
//! answers): it never requests DP power-up or touches another DP or AP register.

use embassy_sync::blocking_mutex::raw::NoopRawMutex;
use embassy_sync::mutex::Mutex;
use embassy_time::{Duration, Timer};

use swd_client::adiv5;

use crate::config::INTERFACES;
use crate::dap::{PortSession, Probe, Target};
use crate::led::{ProbeState, set_state};

/// TARGETSEL values the poll tries, in order, when no DP answers a line reset, since a
/// multidrop DP is silent until selected (see docs/swd-driver.md#swd-multidrop). Core 0
/// of the RP2040.
const MULTIDROP_TARGETS: [u32; 1] = [0x0100_2927];

/// Polls each session's port every 100 ms, taking the probe lock once per port like a
/// command does, so polls run only between commands.
pub async fn poll_task(probe: &'static Mutex<NoopRawMutex, Probe>) {
    loop {
        Timer::after(Duration::from_millis(100)).await;
        for i in 0..INTERFACES {
            poll_session(&mut *probe.lock().await, i);
        }
        let probe = probe.lock().await;
        for (i, session) in probe.sessions.iter().enumerate() {
            let port = probe.session_port(i);
            set_state(port, led_state(session, probe.wire.ports.polled(port)));
        }
    }
}

/// Returns what a session's port LED shows: what the poll found on it, or with polling
/// off, only whether a host session is open.
fn led_state(session: &PortSession, polled: bool) -> ProbeState {
    match (polled, session.target) {
        (false, _) if session.connected => ProbeState::Connected,
        (false, _) => ProbeState::Off,
        (true, Target::Present(_)) => ProbeState::Connected,
        (true, _) => ProbeState::Idle,
    }
}

/// Looks for a target on session `i`'s port, unless its polling is off or its host has
/// a session open.
fn poll_session(probe: &mut Probe, i: usize) {
    // Checked before `bind`, so a port with polling off isn't even routed to.
    if !probe.wire.ports.polled(probe.session_port(i)) {
        probe.sessions[i].target = Target::Unknown;
        return;
    }
    // While a host session is active (DAP_Connect .. DAP_Disconnect), stay off the
    // port: a TARGETSEL would switch a multidrop DP away from the one the host
    // selected, and even a bare DPIDR read is traffic the host didn't schedule.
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
