"""Program for a home-made weather station: a Raspberry Pi Pico running MicroPython.

It sends standard NMEA 0183 sentences over its USB cable, twice a second:

    $WIMWV,240.5,R,3.2,M,A*..                                    wind direction and speed
    $WIXDR,C,14.2,C,AIR,H,61.0,P,HUM,P,1.01320,B,BARO*..         air

Wiring (the Pico's inputs take 3.3 V at most):

    AS5600 (wind vane)       VCC 3V3(OUT)   GND GND   SDA GP4   SCL GP5   DIR GND
    BME280 (air, optional)   VCC 3V3(OUT)   GND GND   SDA GP4   SCL GP5
    reed switch              between GP15 and GND
    or hall sensor           output GP15   GND GND   supply 3V3(OUT), but VBUS (5 V) for an
                             A3144, whose open-collector output only pulls down

Copy this file to the Pico as main.py; it then starts whenever it gets power. The final
calibration is done in the stand's config file (wind_factor, wind_offset_deg), so this
only needs changes for another cup wheel or other pins.
"""
import math
import struct
import time

MAGNETS = 2              # pulses per turn of the cup wheel
CUP_RADIUS_MM = 70       # from the axle to the middle of a cup
CUP_FACTOR = 2.5         # wind speed / cup speed: 2 to 3 for most cup wheels
PIN_CUPS, PIN_SDA, PIN_SCL = 15, 4, 5

METRES_PER_PULSE = 2 * math.pi * CUP_RADIUS_MM / 1000 * CUP_FACTOR / MAGNETS
SEND_MS = 500
STEPS = 4                # speed is averaged over the last STEPS * SEND_MS = 2 s
SHORTEST_US = 3000       # closer pulses are contacts bouncing


def nmea(body):
    x = 0
    for c in body.encode():
        x ^= c
    return "$%s*%02X" % (body, x)


class Cups:
    """Times the pulses, which is exact at low speed too."""

    def __init__(self):
        self.count = 0
        self.last = 0            # time of the last pulse
        self.hist = []

    def pulse(self, now_us):
        if self.count and time.ticks_diff(now_us, self.last) < SHORTEST_US:
            return
        self.last = now_us
        self.count += 1

    def speed(self):
        """m/s; call it every SEND_MS."""
        count, last = self.count, self.last
        if count != self.count:              # a pulse came in between the two
            count, last = self.count, self.last
        if count:
            self.hist.append((count, last))
        if len(self.hist) > STEPS + 1:
            self.hist.pop(0)
        if not self.hist:
            return 0.0
        count0, last0 = self.hist[0]
        if count == count0:
            if len(self.hist) > STEPS:       # no pulse for 2 s: start again from zero, as
                self.count, self.hist = 0, []       # the microsecond clock wraps around
            return 0.0
        dt = time.ticks_diff(last, last0)
        return (count - count0) * METRES_PER_PULSE * 1e6 / dt if dt > 0 else 0.0


class Vane:
    """AS5600: the angle of a magnet on the end of the vane's axle."""

    def __init__(self, i2c):
        self.i2c = i2c
        self.clear()

    def clear(self):
        self.x = self.y = 0.0
        self.n = 0

    def sample(self):
        try:
            d = self.i2c.readfrom_mem(0x36, 0x0B, 3)
        except OSError:
            return
        if d[0] & 0x20:                      # it sees a magnet
            a = ((d[1] & 0x0F) << 8 | d[2]) * 2 * math.pi / 4096
            self.x += math.cos(a)
            self.y += math.sin(a)
            self.n += 1

    def angle(self):
        """Average since the last call in degrees, None without a sensor or magnet."""
        a = math.degrees(math.atan2(self.y, self.x)) % 360 if self.n else None
        self.clear()
        return a


class Air:
    """BME280, or BMP280 (no humidity). Formulas from the Bosch datasheet."""

    def __init__(self, i2c, addr):
        self.i2c, self.addr = i2c, addr
        chip = self.get(0xD0, 1)[0]
        if chip not in (0x60, 0x58):
            raise OSError("not a BME280")
        self.hum = chip == 0x60
        c = self.get(0x88, 26)
        self.T = struct.unpack("<Hhh", c[:6])
        self.P = struct.unpack("<Hhhhhhhhh", c[6:24])
        if self.hum:
            e = self.get(0xE1, 7)
            h2, h3 = struct.unpack("<hB", e[:3])
            h4 = struct.unpack("b", e[3:4])[0] * 16 + (e[4] & 0x0F)
            h5 = struct.unpack("b", e[5:6])[0] * 16 + (e[4] >> 4)
            self.H = (c[25], h2, h3, h4, h5, struct.unpack("b", e[6:7])[0])

    def get(self, reg, n):
        return self.i2c.readfrom_mem(self.addr, reg, n)

    def start(self):
        if self.hum:
            self.i2c.writeto_mem(self.addr, 0xF2, b"\x01")
        self.i2c.writeto_mem(self.addr, 0xF4, b"\x2d")

    def read(self):
        """(degrees C, % or None, bar) of the measurement started before."""
        d = self.get(0xF7, 8)
        adc_p = d[0] << 12 | d[1] << 4 | d[2] >> 4
        adc_t = d[3] << 12 | d[4] << 4 | d[5] >> 4
        adc_h = d[6] << 8 | d[7]
        if adc_t == 0x80000 or adc_p == 0x80000:
            return None
        t1, t2, t3 = self.T
        fine = (adc_t / 16384 - t1 / 1024) * t2 + (adc_t / 131072 - t1 / 8192) ** 2 * t3
        p1, p2, p3, p4, p5, p6, p7, p8, p9 = self.P
        a = fine / 2 - 64000
        b = (a * a * p6 / 32768 + a * p5 * 2) / 4 + p4 * 65536
        a = (1 + (p3 * a * a / 524288 + p2 * a) / 524288 / 32768) * p1
        p = (1048576 - adc_p - b / 4096) * 6250 / a
        p += (p9 * p * p / 2147483648 + p * p8 / 32768 + p7) / 16
        h = None
        if self.hum:
            h1, h2, h3, h4, h5, h6 = self.H
            h = fine - 76800
            h = (adc_h - (h4 * 64 + h5 / 16384 * h)) * (
                h2 / 65536 * (1 + h6 / 67108864 * h * (1 + h3 / 67108864 * h)))
            h = min(100.0, max(0.0, h * (1 - h1 * h / 524288)))
        return fine / 5120, h, p / 1e5


def find_air(i2c):
    for addr in (0x76, 0x77):
        try:
            a = Air(i2c, addr)
            a.start()
            return a
        except OSError:
            pass
    return None


def wind_line(angle, speed):
    return nmea("WIMWV,%s,R,%.2f,M,A" % ("" if angle is None else "%.1f" % angle, speed))


def air_line(t, h, p):
    return nmea("WIXDR,C,%.1f,C,AIR,%sP,%.5f,B,BARO" % (
        t, "" if h is None else "H,%.1f,P,HUM," % h, p))


def main():
    from machine import I2C, Pin
    i2c = I2C(0, sda=Pin(PIN_SDA), scl=Pin(PIN_SCL), freq=100000)
    led = Pin("LED", Pin.OUT)
    cups, vane, air = Cups(), Vane(i2c), None
    pin = Pin(PIN_CUPS, Pin.IN, Pin.PULL_UP)
    pin.irq(lambda _: cups.pulse(time.ticks_us()), Pin.IRQ_FALLING)
    due, n = time.ticks_add(time.ticks_ms(), SEND_MS), 0
    while True:
        vane.sample()
        if time.ticks_diff(due, time.ticks_ms()) > 0:
            time.sleep_ms(25)
            continue
        due = time.ticks_add(due, SEND_MS)
        print(wind_line(vane.angle(), cups.speed()))
        led.toggle()                         # blinking: it runs
        n += 1
        if n % 4 == 0:                       # every 2 s
            try:
                if air is None:
                    air = find_air(i2c)      # also when it is plugged in later
                else:
                    r = air.read()
                    if r:
                        print(air_line(*r))
                    air.start()
            except OSError:
                air = None


if __name__ == "__main__":
    main()
