//! Core probe library: the SWD/ADIv5/CMSIS-DAP stack and USB device. `run()` is its
//! entry point; a watchdog reboots a hung probe into update mode, and `on_panic()`
//! a crashed one.
#![no_std]

// `cfg(probe)` (set by build.rs) is a normal probe build: neither bring-up test.
pub(crate) mod bootloader;
pub mod config;
#[cfg(any(probe, all(feature = "test-swd", not(feature = "test-pins"))))]
pub(crate) mod dap;
pub mod led;
pub mod monitor;
#[cfg(feature = "test-pins")]
pub(crate) mod pin_test;
mod pins;
#[cfg(probe)]
pub(crate) mod poll;
#[cfg(probe)]
pub(crate) mod port;
#[cfg(all(feature = "test-swd", not(feature = "test-pins")))]
pub(crate) mod swd_test;
#[cfg(probe)]
pub(crate) mod usb;

#[cfg(any(feature = "neopixel", probe))]
use embassy_futures::join::join;
#[cfg(not(feature = "neopixel"))]
use embassy_time::{Duration, Timer};
use esp_hal::peripherals;
use esp_hal::usb_serial_jtag::UsbSerialJtag;

/// Peripherals `run()` owns. `rmt` drives the status LED; `timg1` is the hang watchdog's.
///
/// `run` also takes, by number, the GPIOs `config.rs` assigns it: the `PORTS` table's
/// pads, `PIN_NEOPIXEL`, `PIN_PORT_LEDS` (multiport builds) and `PIN_PORT_BUTTON`
/// (`HAS_PORT_BUTTON`). The build checks keep those off one another and off `PIN_I2C_SCL`/`SDA` (the
/// binary's, for the current monitor); a binary that drives a GPIO of its own must stay
/// off them too.
pub struct Peripherals {
    #[cfg(feature = "neopixel")]
    pub rmt: peripherals::RMT<'static>,
    pub usb0: peripherals::USB0<'static>,
    pub gpio20: peripherals::GPIO20<'static>,
    pub gpio19: peripherals::GPIO19<'static>,
    pub usb_device: peripherals::USB_DEVICE<'static>,
    pub spi2: peripherals::SPI2<'static>,
    pub timg1: peripherals::TIMG1<'static>,
}

/// Reboots into update mode, once, so a crashing probe stays flashable over USB. The
/// binary's `#[panic_handler]` calls it.
pub fn on_panic() -> ! {
    bootloader::on_panic()
}

/// Runs the probe forever: update mode if the last boot asked for it or hung, else the
/// build's bring-up test or the CMSIS-DAP probe and its background tasks.
pub async fn run(p: Peripherals) -> ! {
    if bootloader::check_and_clear() {
        bootloader::select_serial_jtag_phy();
        let _jtag = UsbSerialJtag::new(p.usb_device);

        #[cfg(feature = "neopixel")]
        led::bootloader_blink(p.rmt).await;
        #[cfg(not(feature = "neopixel"))]
        loop {
            Timer::after(Duration::from_millis(300)).await;
        }
    }

    #[cfg(feature = "test-pins")]
    {
        let blink = pin_test::pin_blink_task();
        #[cfg(feature = "neopixel")]
        let blink = async { join(led::led_task(p.rmt), blink).await.1 };
        blink.await
    }
    #[cfg(all(feature = "test-swd", not(feature = "test-pins")))]
    {
        let mut swd = dap::swd::SwdDriver::new(p.spi2);
        swd.connect_port(&config::PORTS[0]);
        let test = swd_test::swd_test_task(swd);
        #[cfg(feature = "neopixel")]
        let test = async { join(led::led_task(p.rmt), test).await.1 };
        test.await
    }
    #[cfg(probe)]
    {
        use dap::Probe;
        use embassy_sync::blocking_mutex::raw::NoopRawMutex;
        use embassy_sync::mutex::Mutex;
        use static_cell::StaticCell;

        static PROBE: StaticCell<Mutex<NoopRawMutex, Probe>> = StaticCell::new();

        // Armed before USB init takes the PHY off USB-Serial-JTAG: after that, a hang
        // would leave no USB device to flash through.
        let wdt = bootloader::arm_watchdog(p.timg1);
        let swd = dap::swd::SwdDriver::new(p.spi2);
        let serial = usb::serial();
        let probe = PROBE.init(Mutex::new(Probe::new(swd, serial)));

        // Every task runs forever; each join yields the `!` of the one that says so.
        let usb = usb::usb_task(p.usb0, p.gpio20, p.gpio19, serial, probe);
        #[cfg(feature = "multiport")]
        let usb = async { join(usb, port::port_button_task(probe)).await.0 };
        let usb = async { join(usb, poll::poll_task(probe)).await.0 };
        let usb = async { join(usb, bootloader::feed_watchdog(wdt)).await.0 };
        #[cfg(feature = "neopixel")]
        let usb = async { join(led::led_task(p.rmt), usb).await.1 };
        usb.await
    }
}
