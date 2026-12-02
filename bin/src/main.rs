//! Flashable firmware entry point: boots the ESP32-S3 under esp-rtos, then runs
//! the CMSIS-DAP probe (`esp32_swd::run`) alongside the optional current monitor,
//! whose readings it hands to the probe for `DAP_Vendor4`.
//! A panic, or a hang that trips the library's watchdog, reboots into update mode.
#![no_std]
#![no_main]

use embassy_executor::Spawner;
#[cfg(feature = "current-monitor")]
use embassy_time::Timer;
use esp_hal::clock::CpuClock;
use esp_hal::timer::timg::TimerGroup;

esp_bootloader_esp_idf::esp_app_desc!();

/// A panic reboots into update mode, so the probe can be reflashed over USB.
#[panic_handler]
fn panic(_: &core::panic::PanicInfo) -> ! {
    esp32_swd::on_panic()
}

/// Init the SoC and run the probe and, if built in, the current monitor.
#[esp_rtos::main]
async fn main(_spawner: Spawner) -> ! {
    let config = esp_hal::Config::default().with_cpu_clock(CpuClock::max());
    let peripherals = esp_hal::init(config);

    let timg0 = TimerGroup::new(peripherals.TIMG0);
    esp_rtos::start(timg0.timer0);

    let f1 = esp32_swd::run(esp32_swd::Peripherals {
        #[cfg(feature = "neopixel")]
        rmt: peripherals.RMT,
        usb0: peripherals.USB0,
        gpio20: peripherals.GPIO20,
        gpio19: peripherals.GPIO19,
        usb_device: peripherals.USB_DEVICE,
        spi2: peripherals.SPI2,
        timg1: peripherals.TIMG1,
    });

    #[cfg(feature = "current-monitor")]
    {
        use esp_hal::gpio::AnyPin;
        use esp32_swd::config::{PIN_I2C_SCL, PIN_I2C_SDA};
        // SAFETY: the library's pin checks keep the I2C pins off every GPIO it takes,
        // and nothing else here uses them.
        let (scl, sda) = unsafe { (AnyPin::steal(PIN_I2C_SCL), AnyPin::steal(PIN_I2C_SDA)) };
        let f2 = current_monitor::run(
            current_monitor::Peripherals {
                i2c0: peripherals.I2C0,
                scl,
                sda,
            },
            |m| {
                esp32_swd::monitor::publish(m.map(|m| esp32_swd::monitor::Reading {
                    bus_voltage_mv: m.bus_voltage_mv,
                    current_ma: m.current_ma,
                    power_mw: m.power_mw,
                }))
            },
        );
        embassy_futures::join::join(f1, f2).await;
        loop {
            Timer::after_secs(10).await;
        }
    }
    #[cfg(not(feature = "current-monitor"))]
    f1.await
}
