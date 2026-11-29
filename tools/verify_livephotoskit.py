"""Play camera-produced pairs with Apple's browser player using only local fixtures."""
import argparse
import hashlib
import json
from pathlib import Path, PureWindowsPath
from fractions import Fraction

from playwright.sync_api import sync_playwright


def play(browser, sdk, jpeg, movie):
    page = browser.new_page()
    assets = {
        '/': ('text/html', b'<meta charset="utf-8"><div id="player" style="width:640px;height:360px"></div>'),
        '/player.js': ('application/javascript', sdk),
        '/image.jpg': ('image/jpeg', jpeg.read_bytes()),
        '/video.mov': ('video/quicktime', movie.read_bytes()),
    }
    def serve(route):
        path = route.request.url.removeprefix('http://localhost')
        if path in assets:
            mime, body = assets[path]
            route.fulfill(content_type=mime, body=body)
        else:
            route.abort()
    page.route('http**://**/*', serve)
    try:
        page.goto('http://localhost/')
        page.add_script_tag(url='/player.js')
        return page.evaluate("""async () => {
            const p = LivePhotosKit.Player(document.querySelector('#player'));
            const events = [];
            let lastError = null;
            const finished = new Promise(resolve => {
                let timer = setTimeout(() => resolve('load timeout'), 20000);
                for (const type of ['photoload', 'videoload', 'canplay', 'ended', 'error']) {
                    p.addEventListener(type, event => {
                        events.push(type);
                        if (type === 'canplay') {
                            clearTimeout(timer);
                            const duration = Number.isFinite(p.duration) ? p.duration : 12;
                            timer = setTimeout(() => resolve('playback timeout'),
                                               Math.min(45000, 12000 + duration * 2000));
                            p.playbackStyle = LivePhotosKit.PlaybackStyle.FULL;
                            p.play();
                        }
                        if (type === 'error') lastError = String(event.detail?.error);
                        if (type === 'error' || type === 'ended') {
                            clearTimeout(timer);
                            resolve(type);
                        }
                    });
                }
            });
            p.proactivelyLoadsVideo = true;
            p.photoSrc = '/image.jpg';
            p.videoMimeType = 'video/quicktime';
            p.videoSrc = await (await fetch('/video.mov')).arrayBuffer();
            const outcome = await finished;
            return {outcome, events, lastError, photoTime:p.photoTime, duration:p.duration,
                    frameCount:p.frameTimes?.length, width:p.photoWidth, height:p.photoHeight};
        }""")
    finally:
        page.close()


def exported_pairs(history, media_report):
    if media_report:
        report = json.loads(media_report.read_text(encoding='utf-8'))
        for cover in report['covers']:
            pair = media_report.parent/f"frame-{cover['frame']}"/'iPhone'
            yield pair/'Z30.jpg', pair/'Z30.mov', float(Fraction(cover['timestamp']))
        return
    capture = json.loads(history.read_text(encoding='utf-8'))
    defaults = [take['default_export'] for take in capture['takes'] if 'default_export' in take]
    for selection in [*defaults, *capture['selections'], *capture.get('cold_boot_selections', [])]:
        paths = [history.parent.joinpath(*PureWindowsPath(p).parts[1:]) for p in selection['files']]
        movies = [p for p in paths if p.suffix.upper() == '.MOV']
        if movies:
            movie, = movies
            yield movie.with_suffix('.JPG'), movie, selection['seconds']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument('--history', type=Path)
    inputs.add_argument('--media-report', type=Path, help='Verification JSON from verify_live_card_media.py')
    parser.add_argument('--sdk', type=Path, required=True, help="Apple's livephotoskit.js")
    parser.add_argument('--browser', type=Path, help='Installed Chromium-based browser executable')
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    sdk = args.sdk.read_bytes()
    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.browser, args=['--autoplay-policy=no-user-gesture-required'])
        version = browser.version
        for jpeg, movie, seconds in exported_pairs(args.history, args.media_report):
            result = play(browser, sdk, jpeg, movie)
            result.update(movie=movie.name, expected=seconds)
            results.append(result)
        browser.close()
    passed = bool(results) and all(r['outcome']=='ended' and r.get('photoTime') is not None
                                   and abs(r['photoTime']-r['expected'])<=0.001
                                   and r['width'] and r['height'] and r.get('frameCount',0)>1
                                   for r in results)
    report = dict(passed=passed, browser=version, sdk_sha256=hashlib.sha256(sdk).hexdigest(), results=results)
    args.report.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
