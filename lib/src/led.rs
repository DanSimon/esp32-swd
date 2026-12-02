//! Probe status LEDs: the onboard Neopixel and, on multiport builds, a WS2812 strip with
//! one LED per port. The state-tracking API (`ProbeState`, `set_state`, `note_transfer`)
//! is always compiled and has no hardware dependency, so the DAP command handlers can
//! call it unconditionally; the rendering (`led_task`, `bootloader_blink`) is compiled
//! only under the `neopixel` feature.

use core::cell::RefCell;

use critical_section::Mutex;

#[cfg(feature = "neopixel")]
use embassy_time::{Duration, Ticker, Timer};
#[cfg(feature = "neopixel")]
use esp_hal::{
    gpio::AnyPin,
    peripherals,
    rmt::{PulseCode, Rmt},
    time::Rate,
};
#[cfg(feature = "neopixel")]
use esp_hal_smartled::{SmartLedsAdapter, buffer_size};
#[cfg(feature = "neopixel")]
use smart_leds::{RGB8, SmartLedsWrite};

/// What one port's LED shows.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum ProbeState {
    /// No target found → solid red.
    Idle,
    /// Target found, or a host session open on a port with polling off → solid green;
    /// white blink while transferring.
    Connected,
    /// Nothing is known about the port: polling is off and no host session is open, or
    /// it isn't the selected port (lines mode) → off.
    Off,
}

/// Status slots, one per port (the strip's LEDs, in order); the onboard LED shows
/// them all at once.
pub const SLOTS: usize = crate::config::PORT_COUNT;

/// The per-port strip's data pin, if this build drives one.
#[cfg(all(feature = "neopixel", feature = "multiport"))]
const STRIP_PIN: Option<u8> = crate::config::PIN_PORT_LEDS;
/// The per-port strip's data pin: none without both `neopixel` and a multiport mode.
#[cfg(not(all(feature = "neopixel", feature = "multiport")))]
const STRIP_PIN: Option<u8> = None;

/// Whether this build drives a per-port LED strip (`DAP_Vendor3` bit 5).
pub const HAS_STRIP: bool = STRIP_PIN.is_some();

/// Every slot's state and transfer latch.
struct Slots {
    state: [ProbeState; SLOTS],
    /// Counts down LED ticks; while > 0 a `Connected` slot blinks white.
    latch: [u8; SLOTS],
}

impl Slots {
    /// Every port `Idle`, or `Off` in a probe build whose polling starts off; lines
    /// mode starts with only port 0 selected, the rest `Off`.
    const fn new() -> Self {
        let first = if cfg!(all(probe, not(feature = "poll"))) {
            ProbeState::Off
        } else {
            ProbeState::Idle
        };
        #[cfg(not(feature = "multiport-lines"))]
        let state = [first; SLOTS];
        #[cfg(feature = "multiport-lines")]
        let state = {
            let mut s = [ProbeState::Off; SLOTS];
            s[0] = first;
            s
        };
        Self {
            state,
            latch: [0; SLOTS],
        }
    }
}

static SLOTS_STATE: Mutex<RefCell<Slots>> = Mutex::new(RefCell::new(Slots::new()));

// Ticks (of the 50 ms `led_task` interval) to keep blinking white after the last
// transfer command. One tick is enough: host traffic re-arms the latch far faster
// than it decays, so the LED blinks continuously for as long as transfers flow.
const TRANSFER_LATCH_TICKS: u8 = 1;

#[cfg(feature = "neopixel")]
const WHITE: RGB8 = RGB8 { r: 6, g: 6, b: 6 };
#[cfg(feature = "neopixel")]
const GREEN: RGB8 = RGB8 { r: 0, g: 16, b: 0 };
#[cfg(feature = "neopixel")]
const RED: RGB8 = RGB8 { r: 16, g: 0, b: 0 };
#[cfg(feature = "neopixel")]
const PURPLE: RGB8 = RGB8 { r: 16, g: 0, b: 16 };
#[cfg(feature = "neopixel")]
const OFF: RGB8 = RGB8 { r: 0, g: 0, b: 0 };

/// Set `port`'s state. Anything but `Connected` also stops its transfer blink.
pub fn set_state(port: usize, state: ProbeState) {
    critical_section::with(|cs| {
        let mut slots = SLOTS_STATE.borrow_ref_mut(cs);
        slots.state[port] = state;
        if state != ProbeState::Connected {
            slots.latch[port] = 0;
        }
    });
}

/// Call whenever a DAP_Transfer or DAP_TransferBlock command runs on `port`.
pub fn note_transfer(port: usize) {
    critical_section::with(|cs| {
        SLOTS_STATE.borrow_ref_mut(cs).latch[port] = TRANSFER_LATCH_TICKS;
    });
}

/// RMT buffer for the onboard LED.
#[cfg(feature = "neopixel")]
const ONBOARD_BUF: usize = buffer_size(1);
/// RMT buffer for the per-port strip.
#[cfg(feature = "neopixel")]
const STRIP_BUF: usize = buffer_size(SLOTS);

/// The LED outputs: the onboard Neopixel on RMT channel 0 and, when built in, the
/// per-port strip on channel 1.
#[cfg(feature = "neopixel")]
struct Leds<'a> {
    onboard: SmartLedsAdapter<'a, ONBOARD_BUF>,
    strip: Option<SmartLedsAdapter<'a, STRIP_BUF>>,
}

#[cfg(feature = "neopixel")]
impl<'a> Leds<'a> {
    fn new(
        rmt: peripherals::RMT<'static>,
        onboard_buf: &'a mut [PulseCode; ONBOARD_BUF],
        strip_buf: &'a mut [PulseCode; STRIP_BUF],
    ) -> Self {
        let rmt = Rmt::new(rmt, Rate::from_mhz(80)).unwrap();
        // SAFETY: `pins.rs`'s compile checks keep `PIN_NEOPIXEL` off the port table and
        // every other pin the probe uses, and only one `Leds` exists at a time (update
        // mode and the probe never both run), so nothing else holds it.
        let pin = unsafe { AnyPin::steal(crate::config::PIN_NEOPIXEL) };
        let onboard = SmartLedsAdapter::new(rmt.channel0, pin, onboard_buf);
        let strip = STRIP_PIN.map(|n| {
            // SAFETY: `pins.rs`'s compile checks keep `PIN_PORT_LEDS` off the port
            // table and every other pin the probe uses, so nothing else holds it.
            let pin = unsafe { AnyPin::steal(n) };
            SmartLedsAdapter::new(rmt.channel1, pin, strip_buf)
        });
        Self { onboard, strip }
    }

    /// Show `onboard` on the onboard LED and `ports` on the strip, if there is one.
    fn show(&mut self, onboard: RGB8, ports: &[RGB8; SLOTS]) {
        self.onboard.write([onboard]).ok();
        if let Some(strip) = &mut self.strip {
            strip.write(ports.iter().copied()).ok();
        }
    }
}

/// The color for `state`, advancing `blink_on`, the LED's blink phase. A blink
/// starts from "on" each time transfers start.
#[cfg(feature = "neopixel")]
fn color(state: ProbeState, latched: bool, blink_on: &mut bool) -> RGB8 {
    if state == ProbeState::Connected && latched {
        *blink_on = !*blink_on;
        return if *blink_on { WHITE } else { OFF };
    }
    *blink_on = true;
    match state {
        ProbeState::Idle => RED,
        ProbeState::Connected => GREEN,
        ProbeState::Off => OFF,
    }
}

/// Render the probe status to the LEDs every 50 ms; runs forever. Each strip LED
/// shows its port. The onboard LED sums them up: green while any port is green
/// (blinking on any port's transfers), else red while any is red, else off.
#[cfg(feature = "neopixel")]
pub async fn led_task(rmt: peripherals::RMT<'static>) {
    let mut onboard_buf = [PulseCode::end_marker(); ONBOARD_BUF];
    let mut strip_buf = [PulseCode::end_marker(); STRIP_BUF];
    let mut leds = Leds::new(rmt, &mut onboard_buf, &mut strip_buf);

    let mut blink_on = true;
    let mut port_blink_on = [true; SLOTS];
    let mut ticker = Ticker::every(Duration::from_millis(50));

    loop {
        let (state, latch) = critical_section::with(|cs| {
            let mut slots = SLOTS_STATE.borrow_ref_mut(cs);
            let snapshot = (slots.state, slots.latch);
            for l in &mut slots.latch {
                *l = l.saturating_sub(1);
            }
            snapshot
        });

        let ports: [RGB8; SLOTS] =
            core::array::from_fn(|i| color(state[i], latch[i] > 0, &mut port_blink_on[i]));
        let any = if state.contains(&ProbeState::Connected) {
            ProbeState::Connected
        } else if state.contains(&ProbeState::Idle) {
            ProbeState::Idle
        } else {
            ProbeState::Off
        };
        let onboard = color(any, latch.iter().any(|&l| l > 0), &mut blink_on);

        leds.show(onboard, &ports);
        ticker.next().await;
    }
}

/// Blink every LED purple while the probe is in update mode; runs forever.
#[cfg(feature = "neopixel")]
pub async fn bootloader_blink(rmt: peripherals::RMT<'static>) -> ! {
    let mut onboard_buf = [PulseCode::end_marker(); ONBOARD_BUF];
    let mut strip_buf = [PulseCode::end_marker(); STRIP_BUF];
    let mut leds = Leds::new(rmt, &mut onboard_buf, &mut strip_buf);
    let mut on = true;
    loop {
        let c = if on { PURPLE } else { OFF };
        leds.show(c, &[c; SLOTS]);
        on = !on;
        Timer::after(Duration::from_millis(300)).await;
    }
}
