#!/usr/bin/env python3
"""Summarize the last two R1 suspend cycles via ADB or from a saved console."""
import argparse
import re
import subprocess
from pathlib import Path

READ = r"""
set -e
cd /
if ! grep -q ' /sys/fs/pstore pstore ' /proc/mounts; then
    mount -t pstore -o ro pstore /sys/fs/pstore
    trap 'umount /sys/fs/pstore' EXIT
    mounted_here=yes
fi
if [ ! -r /sys/fs/pstore/console-ramoops-0 ]; then
    echo "No console-ramoops-0" >&2
    exit 1
fi
cat /sys/fs/pstore/console-ramoops-0
for file in /sys/fs/pstore/pmsg-ramoops-*; do
    if [ -r "$file" ]; then
        echo
        cat "$file"
    fi
done
if [ "$mounted_here" = yes ]; then
    umount /sys/fs/pstore
    trap - EXIT
fi
if [ -r /sys/module/ramoops/parameters/boot_rsr ]; then
    echo
    echo "R1BOOT rsr=$(cat /sys/module/ramoops/parameters/boot_rsr)"
fi
echo __READ_OK__
"""


def work_symbols(path):
    """Resolve built-in callbacks using the System.map of the flashed image."""
    entries = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] in ('T', 't'):
            entries[fields[2]] = int(fields[0], 16)
    if '_text' not in entries:
        raise ValueError('Missing _text in System.map')
    return {addr - entries['_text']: name for name, addr in entries.items()}


def clock_summary(phases):
    # X1600 CPCCR mux tables from clk-x1600.c. CPCSR bit 0 signals busy.
    samples = []
    for _, msg in phases:
        match = re.fullmatch(r'clock (\w+) cpccr=([0-9a-f]{8}) cpcsr=([0-9a-f]{8})', msg)
        if not match:
            continue
        stage, control, status = match.groups()
        reg = int(control, 16)
        sclka = ('STOP', 'EXT', 'APLL', 'unknown')[reg >> 30]
        source = ('STOP', sclka, 'MPLL', 'unknown')[(reg >> 28) & 3]
        cpu, l2 = (reg & 15) + 1, ((reg >> 4) & 15) + 1
        busy = ' BUSY' if int(status, 16) & 1 else ''
        samples.append((stage, source, cpu, l2, busy))
    pll = re.findall(r'pll (\w+) apll=([0-9a-f]{8}) mpll=([0-9a-f]{8})',
                     '\n'.join(msg for _, msg in phases))
    changes = [msg for _, msg in phases if msg.startswith('mux switch ')]
    if not samples:
        return changes
    lines = ['Clock (CPU/L2 div): ' + ' | '.join(
        f'{stage} {src} /{cpu}/{l2}{busy}' for stage, src, cpu, l2, busy in samples)]
    lines.extend(changes)
    if pll:
        lines.append('PLL initial sample: ' + '/'.join(pll[0][1:]))
        # X1600 PLL_DESC: M/N/OD fields occupy bits 31..8, low bits include status.
        for prev, cur in zip(pll, pll[1:]):
            if any(a[:6] != b[:6] for a, b in zip(prev[1:], cur[1:])):
                lines.append('PLL parameters changed at ' + cur[0] + ': ' + '/'.join(cur[1:]))
    if any(s[1] != 'APLL' for s in samples):
        lines.append('Warning: non-APLL or unknown CPU source')
    before = None
    for stage, *state in samples:
        if stage == 'before':
            before = state
        elif stage in ('wake', 'restored') and before:
            if state[0] != before[0]:
                lines.append(f'CPU source changed at {stage}')
            if stage == 'restored':
                if state[1:3] != before[1:3]:
                    lines.append('CPU/L2 dividers not restored')
                before = None
    if before:
        lines.append('Missing post-wakeup clock sample')
    return lines


def timeline(log):
    # Console and pmsg are separate rings. Use CLOCK_BOOTTIME, not file order.
    return sorted(((int(ms), source, msg) for source, ms, msg in
                   re.findall(r'R1(HW|WAKE) boot_ms=(\d+) ([^\r\n\x00]+)', log)),
                  key=lambda row: row[0])


def display_summary(hw):
    """Show the last panel operation even when unrelated IRQs follow it."""
    report = []
    modes = [(i, msg) for i, (_, msg) in enumerate(hw) if msg.startswith("idle-test mode=")]
    if modes:
        pos, mode = modes[-1]
        window = hw[pos:]
        end = next((i for i, (_, msg) in enumerate(window) if msg.startswith("idle-test end")), None)
        window = window[:end]
        polls = sum(msg.startswith("+ poll") for _, msg in window)
        waits = sum(msg.startswith("+ idle") for _, msg in window)
        report.append(f"{mode} poll_entries={polls} idle_entries={waits}")
        for label, prefixes in (("Timer IRQ", ("+ ost ", "- ost ")), ("Display sleep", ("sleep ",))):
            tail = [f"{ms} {msg}" for ms, msg in window if msg.startswith(prefixes)]
            if tail:
                report.append(label + ": " + " | ".join(tail[-2:]))
    start = next((i for i in reversed(range(len(hw))) if hw[i][1] == "+ display 0"), None)
    if start is not None:
        wake = hw[start:]
        returned = next((ms for ms, msg in wake if msg.startswith("- display 0 ")), None)
        status = "no return recorded" if returned is None else f"returned after {returned - wake[0][0]} ms"
        report.append("Unblank: " + status)
        stages = [(ms, msg) for ms, msg in wake if re.match(
            r"(?:[+-] )?(?:display|dpu|panel|rail|backlight) ", msg)]
        report.append("Display: " + " | ".join(f"{ms} {msg}" for ms, msg in stages[-4:]))
        idle = [(ms, msg) for ms, msg in wake if msg.startswith(("+ idle", "- idle"))]
        if idle:
            report.append("Idle: " + " | ".join(f"{ms} {msg}" for ms, msg in idle[-2:]))
    for label, pattern in (("PWM", r"(?:[+-] )?pwm "), ("LED", r"led ")):
        values = [f"{ms} {msg}" for ms, msg in hw if re.match(pattern, msg)]
        if values:
            report.append(label + ": " + " | ".join(values[-3:]))
    return report


def device_summary(hw):
    report = []
    settings = next((msg for _, msg in hw if msg.startswith("isolation ")), "")
    if settings:
        report.append(settings)
    for device in ("touch", "sd"):
        rows = [(ms, msg) for ms, msg in hw if msg.lstrip("+- ").startswith(device + " ")]
        held = next((ms for ms, msg in rows if " deferred ms=" in msg), None)
        if held is None and f"{device}=1" in settings:
            report.append(f"{device}: no deferral recorded")
        if rows:
            tail = " | ".join(f"{ms} {msg}" for ms, msg in rows[-3:])
            suffix = f" deferred at {held} ms" if held is not None else ""
            report.append(f"{device}{suffix}: {tail}")
    return report


def minimal_events(log):
    return [(int(ms), msg) for ms, msg in
            re.findall(r'R1MIN ms=(\d+) ([^\r\n\x00]+)', log)]


def minimal_summary(events):
    states = ("unknown", "charging", "discharging", "not charging", "full")
    starts = [i for i, (_, msg) in enumerate(events) if msg == "resume"]
    report = []
    waiting = {}
    start = starts[-2] if len(starts) >= 2 else 0
    before = [event for event in events[:start] if event[1].startswith("charge ")]
    for ms, msg in before[-6:] + events[start:]:
        if msg == "resume":
            waiting.clear()
        if msg.startswith("charge cw="):
            msg = re.sub(r'cw=([0-4])\b', lambda m: "cw=" + states[int(m[1])], msg)
        match = re.fullmatch(r'(touch|sd) (wait=\d+|released|cancelled)', msg)
        if match:
            name, phase = match.groups()
            if phase.startswith("wait="):
                waiting[name] = ms
            elif name in waiting:
                msg += f" after {ms - waiting.pop(name)} ms"
        report.append(f"{ms} ms {msg}")
    return report


def summarize(log, symbols=None):
    events = minimal_events(log)
    if events and "R1PM " not in log:
        return "\n".join(minimal_summary(events))
    report = [kernel_summary(log, symbols)]
    boot = re.search(r'R1BOOT rsr=(\d+)', log)
    if boot:
        report.append(f"Current boot RSR: {int(boot[1]):08x}")
    cycles = []
    for line in log.splitlines():
        if not line.startswith("R1WAKE "):
            continue
        marker = line[len("R1WAKE "):]
        if " enter at unix " in marker or not cycles:
            cycles.append([])
        cycles[-1].append(marker)
    for cycle in cycles[-2:]:
        completed = next((x for x in cycle if "display sequence finished" in x), None)
        last = [x for x in cycle if " watchdog " not in x]
        report.append("Player: " + (completed or " | ".join(last[-3:])))
        for x in cycle:
            if " waits " in x or "state=D " in x or "watchdog UI thread" in x:
                report.append(x)
        if not completed and any("KEY_POWER" in x for x in cycle):
            report.append("Power event recorded, no display completion recorded")
    for section in re.split(r'R1PM \d+ suspend begin', log)[-2:]:
        for rails in re.findall(r"R1PM \d+ \+ rails ([^\r\n]+)", section):
            report.append("PMIC: " + rails)
        hw = [(ms, msg) for ms, src, msg in timeline(section) if src == 'HW']
        if not hw:
            continue
        report.extend(device_summary(hw))
        report.extend(display_summary(hw))
        report.append("Kernel: " + " | ".join(f"{ms} {msg}" for ms, msg in hw[-3:]))
        for ms, msg in hw:
            if msg.startswith(("blocked tid=", "pmic status", "pmic read failed")) or re.search(r'(rc|data)=-\d+', msg):
                report.append(f"{ms} {msg}")
        reset = re.findall(r"R1PM \d+ reset (\w+) rsr=(\w+)", section)
        if reset:
            report.append("RSR: " + " ".join(dict.fromkeys(value for _, value in reset)))
    return '\n'.join(report)


def kernel_summary(log, symbols=None):
    starts = list(re.finditer(r'R1PM \d+ suspend begin', log))
    if not starts:
        return cycle_summary(log, symbols)
    reports = []
    previous = None
    for i in range(max(0, len(starts) - 2), len(starts)):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(log)
        cycle = log[starts[i].start():end]
        reports.append(f'Cycle {i + 1}: ' + cycle_summary(cycle, symbols))
        armed = sorted(re.findall(r'R1PM \d+ armed ([^\r\n]+)', cycle))
        reached = ' platform enter' in cycle
        if armed or reached:
            reports.append('Armed: ' + (' | '.join(armed) or 'none recorded'))
        if reached and previous is not None and armed != previous:
            reports.append('Wake IRQ configuration changed')
        if reached:
            previous = armed
        for kind in ('intc mask=', 'wake irq=', 'devices complete irq=', 'cpufreq hold rc=', 'governor pending='):
            values = re.findall(r'R1PM \d+ ' + kind + r'([^\r\n]+)', cycle)
            if values:
                reports.append(kind + ', '.join(values))
        if ' clock before ' in cycle and ' clock wake ' not in cycle:
            reports.append('No return from low power recorded')
    return '\n'.join(reports)


def cycle_summary(log, symbols=None):
    rows = []
    for kind, number, msg in re.findall(r'R1(PM|EV) (\d+) ([^\r\n]+)', log):
        if kind == 'PM' and msg.startswith('suspend begin'):
            rows.clear()
        if symbols and msg.startswith('+ work '):
            offset = re.search(r'offset=([0-9a-f]+)', msg)
            if offset:
                msg += ' ' + symbols.get(int(offset[1], 16), '?')
        rows.append((kind, int(number), msg))
    phases = [(n, msg) for k, n, msg in rows if k == 'PM']
    if not phases:
        return 'No R1PM markers found'
    status = 'exit recorded' if any(msg.startswith('suspend exit') for _, msg in phases) else 'no exit recorded'
    result = [status + ': ' + ' | '.join(f'{n} {m}' for n, m in phases[-5:])]
    result.extend(clock_summary(phases))
    events = [(n, m) for k, n, m in rows if k == 'EV']
    pending = []
    for _, msg in events:
        match = re.match(r'([+-]) ((?:hw)?irq|handler|switch|work|pool|idle_call|idle) (\d+)\b', msg)
        if not match:
            continue
        sign, name, ident = match.groups()
        key = (name, ident)
        if sign == '+':
            pending.append((key, msg))
        else:
            for i in reversed(range(len(pending))):
                if pending[i][0] == key:
                    pending.pop(i)
                    break
    result.append(f'Events: {len(events)}')
    for label, prefixes in [('Worker', ('+ work ', '- work ', 'worker ', '+ pool ', '- pool ')),
                            ('Idle', ('+ idle', '- idle'))]:
        recent = [m for _, m in events if m.startswith(prefixes)]
        if recent:
            result.append(label + ': ' + ' | '.join(recent[-4:]))
    if events:
        result.append('Last events: ' + ' | '.join(m for _, m in events[-4:]))
        if events[-1][0] >= 256:
            result.append('Event budget exhausted')
    if pending:
        result.append('No matching return recorded: ' + ' | '.join(m for _, m in pending[-4:]))
    if rows[-1][0] == 'EV':
        result.append('Last marker was an event')
    for line in log.splitlines():
        if line.startswith('ECC:') and 'No errors' not in line:
            result.append(line)
    return '\n'.join(result)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', nargs='?', type=Path)
    parser.add_argument('--timeline', action='store_true', help='Show interleaved kernel and player events')
    parser.add_argument('--save', type=Path, help='Save raw log to a new file')
    parser.add_argument('--map', type=Path, help='System.map matching the flashed kernel')
    args = parser.parse_args()
    try:
        symbols = work_symbols(args.map) if args.map else None
        raw = args.file.read_bytes() if args.file else subprocess.check_output(
            ['adb', 'shell', READ], timeout=20)
        if not args.file:
            raw, ok, response = raw.rpartition(b'__READ_OK__')
            if not ok:
                parser.exit(1, 'ADB read failed: ' + response[-180:].decode(errors='replace') + '\n')
        if args.save:
            with args.save.open('xb') as out:
                out.write(raw)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'{error}\n')
    log = raw.decode(errors='replace')
    print(summarize(log, symbols))
    if args.timeline:
        for ms, message in minimal_events(log):
            print(ms, "MIN", message)
        for ms, source, message in timeline(log):
            print(ms, source, message)
