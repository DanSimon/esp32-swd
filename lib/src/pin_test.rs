//! Hardware bring-up test (`test-pins` feature): blinks port 0's SWDIO, SWCLK and
//! nRESET (`config::PORTS[0]`) in sequence so the wiring can be checked with a scope
//! or LED.

use embassy_time::{Duration, Timer};
use esp_hal::gpio::{AnyPin, Level, Output, OutputConfig};

use crate::config::PORTS;

/// Blink `pin` five times.
async fn blink(pin: &mut Output<'_>) {
    for _ in 0..5u8 {
        pin.set_high();
        Timer::after(Duration::from_millis(200)).await;
        pin.set_low();
        Timer::after(Duration::from_millis(200)).await;
    }
}

/// Take pad `n` as a push-pull output, starting low.
fn output(n: u8) -> Output<'static> {
    // SAFETY: the pin checks (`pins.rs`) keep port 0's pads off every other pin the
    // firmware uses, and nothing else touches the wire in a `test-pins` build.
    Output::new(
        unsafe { AnyPin::steal(n) },
        Level::Low,
        OutputConfig::default(),
    )
}

/// Blink SWDIO, then SWCLK, then nRESET (if port 0 has one), forever.
pub async fn pin_blink_task() -> ! {
    let port = &PORTS[0];
    let mut swdio = output(port.swdio);
    let mut swclk = output(port.swclk);
    let mut nreset = port.nreset.map(output);

    loop {
        blink(&mut swdio).await;
        Timer::after(Duration::from_millis(600)).await;

        blink(&mut swclk).await;
        Timer::after(Duration::from_millis(600)).await;

        if let Some(nreset) = &mut nreset {
            blink(nreset).await;
            Timer::after(Duration::from_millis(600)).await;
        }
    }
}
