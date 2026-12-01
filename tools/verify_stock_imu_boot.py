"""Compare cold stock Z30 boots with an empty I2C bus and a stationary ICM-42605."""
import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path


def boot(command, env, seconds, log):
    task_log = log.with_suffix('.task.log')
    # Observe the original task's post-read success branch. Other callers
    # can read the same sensor registers, so bus traffic alone is insufficient.
    command = [*command, '-d', 'exec,nochain', '-dfilter', '0x1021c350..0x1021c372',
               '-D', str(task_log.resolve())]
    with log.open('xb') as output:
        process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=output)
        try:
            process.wait(timeout=seconds)
            raise RuntimeError(f'QEMU exited before the observation ended. See {log}')
        except subprocess.TimeoutExpired:
            process.terminate()
        finally:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    trace = log.read_text(errors='replace')
    samples = re.findall(r'^Z30_IMU_ACCEL_READS count=(\d+) time_ns=(\d+)$', trace, re.M)
    with task_log.open() as blocks:
        successes = sum(line.startswith('Trace ') and '/000000001021c368/' in line for line in blocks)
    return {
        'nack_at_sensor': trace.count('Z30_I2C_NACK ch=2 address=0x68 '),
        'reset_write_observed': 'Z30_IMU write bank=0 reg=11 bytes=2' in trace,
        'completed_accel_reads_at_log_points': [(int(n), int(t)) for n, t in samples],
        'stock_task_success_blocks': successes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('qemu', 'stock', 'sd-image', 'output'):
        parser.add_argument('--'+arg, required=True, type=Path)
    parser.add_argument('--seconds', type=int, default=16)
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error('--seconds must be positive')
    digest = hashlib.sha256(args.stock.read_bytes()).hexdigest()
    if digest != '8a99ced2d8220729ba067587b0624bf30c81757abc5d728768134b1c7fd457fa':
        parser.error('--stock must be the original Z30 C 1.20 EG image')
    command = [str(args.qemu.resolve()), '-M', 'nikon-z30-display', '-smp', '2',
               '-accel', 'tcg,thread=single', '-display', 'none', '-serial', 'none',
               '-monitor', 'none', '-chardev', 'stdio,id=z30uart', '-bios', str(args.stock.resolve()),
               '-drive', f'file={args.sd_image.resolve()},if=sd,index=0,format=raw,snapshot=on',
               '-device', 'loader,addr=0x10020000,cpu-num=0', '-device', 'loader,addr=0x10020000,cpu-num=1',
               '-icount', 'shift=6,align=off,sleep=off']
    env = {k: v for k, v in os.environ.items() if not k.startswith('Z30_')}
    env['Z30_MMIO_QUIET'] = '1'
    args.output.mkdir(parents=True, exist_ok=False)
    control = boot(command, env, args.seconds, args.output/'empty-bus.log')
    sensor = boot(command, dict(env, Z30_ICM42605_TEST='1'), args.seconds, args.output/'sensor.log')
    result = dict(stock_sha256=digest, wall_seconds_per_boot=args.seconds, empty_bus=control, sensor=sensor)
    report = args.output/'comparison.json'
    report.write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
    samples = sensor['completed_accel_reads_at_log_points']
    if (not control['nack_at_sensor'] or control['completed_accel_reads_at_log_points']
            or control['stock_task_success_blocks'] or sensor['stock_task_success_blocks'] < 64
            or sensor['nack_at_sensor'] or not sensor['reset_write_observed']
            or len(samples) < 2 or samples[-1][0] < 64 or samples[-1][1] <= samples[0][1]):
        raise RuntimeError(f'Stock sensor startup was not demonstrated. See {report}')
    print(f'Completed at least {samples[-1][0]} six-byte accelerometer reads. See {report}')


if __name__ == '__main__':
    main()
