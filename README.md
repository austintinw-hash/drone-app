# Drone App - fly, photograph, identify, store

An autonomous drone survey in one small Python project:

```
   main.py  (terminal)        webapp.py  (browser)
      \                        /
       +------ mission.py ----+   the flight, written once:
      |
      +-- drone.py    connect (mock drone OR real drone via MAVSDK)
      |                 arm -> takeoff -> fly waypoints -> land
      |
      +-- camera.py   one photo at every stop
      |                 (drawn test photo, sample photos, or a real camera command)
      |
      +-- vision.py   Gemini "gemini-2.5-flash" reads the photo
      |                 -> species name + short description (guaranteed JSON)
      |
      +-- lens.py     the /lens page: your phone as the camera, answered by
      |                 your own Teachable Machine model (no Gemini, no key)
      |
      +-- storage.py  Supabase
                        -> photo uploaded to the "drone-photos" bucket
                        -> row (species, description, photo URL, GPS) in "sightings"
```

You do **not** need a drone to run it. The whole app works in **mock mode**
(a pretend drone that flies instantly), so you can develop and test everything
on your laptop, then flip one line in `.env` to fly for real.

---

## Start here: the browser app

Double-click **`start_app.bat`**. It makes the virtual environment on first run,
installs the dependencies, and opens
<http://127.0.0.1:8000> with four tabs:

| tab | what it is for |
|---|---|
| **Fly** | map of the route, click **+ Add** to drop waypoints, drag pins to move them, **Start mission** / **Stop & land**, live log and photo cards while it flies |
| **Sightings** | everything already stored in Supabase, with photos and species |
| **Setup** | the same `--check` test as green/red rows, one click |
| **Help** | quick start, safety notes and the terminal commands |

Mode, connection, takeoff height and the route live in the left panel.
**Save route & settings to .env** makes them the defaults for every future launch.

It is the same mission code as the terminal (`mission.py`), so nothing you learn
in one place is different in the other. Prefer typing?

```bash
python webapp.py               # opens http://127.0.0.1:8000
python webapp.py --port 8080   # pick another port
python webapp.py --lan         # also open it on your phone over Wi-Fi (no password!)
```

The page can fly a drone, so by default it only answers on this computer. Only
use `--lan` on a network you trust, and close the black window when you are done.

---

## Point your phone at a plant (the phone lens)

A second, much simpler mode: your phone is the camera. Open **`/lens`** on the
phone and point it at a robin, a dandelion, a squirrel - the name under the
picture changes by itself.

This does **not** use Gemini. It runs **your own Teachable Machine model** on the
phone, which means no API key, no 20-a-day limit, and an answer in a fraction of
a second. The trade is that it only knows the classes you trained it on - a plant
it has never seen will be called whatever it resembles most.

| | on the phone (`--lan --https`) | on this computer |
|---|---|---|
| the picture | live video, recognised continuously - after a one-time certificate install | live video from the webcam, recognised continuously |
| pause / save | both work, including the real GPS position | both work |
| without `--https` | one photo at a time: the button opens the phone's camera app | unchanged |

```bash
python webapp.py --lan      # then type the address it prints into the phone
```

It prints something like `phone lens : http://192.168.1.20:8000/lens?k=...`. Both
the phone and the computer must be on the same Wi-Fi.

There are two ways to open it, because browsers only give a page the live camera
(`getUserMedia`) and the GPS (`geolocation`) when the page is **secure** - https,
or `localhost`.

**Plain http** (the default, nothing to install): the phone gets the camera app,
one photo at a time, and **Save to survey** needs `DRY_RUN=true` because there
is no position to store. On this computer the same page is secure as far as the
browser is concerned (`127.0.0.1`), so the **webcam** runs live there.

**With `--https`** the phone gets the real thing: live video, the answer running
as you move, and a GPS position. The app makes its own certificate the first
time, because no certificate authority will issue one for `192.168.x.x`:

```bash
python webapp.py --lan --https
```

It prints two addresses. `--https` opens the phone lens by itself, so
`python webapp.py --https` is the same run with one switch. `--lan` on its own
still means plain http, with no certificate.

Open the `/trust.crt?k=...` one **once**, on every device
that should show the padlock - it downloads `drone-survey-ca.crt` - and install it
as a **certificate authority** (a root), not as a personal certificate:

| device | steps |
|---|---|
| **Android** | Settings -> Security -> Encryption & credentials -> Install a certificate -> CA certificate -> Install anyway -> pick the downloaded file |
| **iPhone / iPad** | Settings -> Profile Downloaded -> Install; then Settings -> General -> About -> Certificate Trust Settings -> turn on *Drone Survey phone lens CA* |
| **this computer** (optional) | Win+R -> `certmgr.msc` -> **Trusted Root Certification Authorities** -> **Certificates** -> right-click -> **All Tasks -> Import** -> Next -> **Current User** -> Next -> *Place all certificates in the following store* -> **Browse -> Trusted Root Certification Authorities** -> Next -> Finish -> **Yes** to the warning |

Two choices matter in the Windows wizard: **Current User** (no administrator
password, and it is the store Chrome and Edge read) and the **Trusted Root**
store. Leave *Automatically select the certificate store* alone - it can file the
certificate under *Intermediate Certification Authorities*, where the browser
ignores it. Double-clicking the downloaded file opens the same wizard.

Then open the `https://192.168.x.x:8001/lens?k=...` address. The browser's
**not secure** label is gone and the camera runs live. Nothing is exposed: the
certificate names only this computer's addresses on this Wi-Fi, and it is worth
nothing to anybody who has not installed it. The files live in `certs/` next to
the app - the `.pem` ending in `-key` must never be shared; only
`drone-survey-ca.pem` is meant to travel, and `/trust.crt` serves exactly that.

Installing on this computer is only needed to open the `https://192.168.x.x:8001`
address in its own browser: `http://127.0.0.1:8000/lens` counts as secure already,
so the webcam runs live there with no certificate at all.

If the Wi-Fi hands this computer a new address the app quietly makes a new server
certificate and keeps the same authority, so the phone does not have to install
anything again.

### Removing the certificate again

Nothing in the app depends on it: a device that does not have it simply gets the
browser warning, and the lens on this computer stays secure on its own.

| device | steps |
|---|---|
| **Android** | Settings -> Security -> Encryption & credentials -> Trusted credentials -> **User** tab -> *Drone Survey phone lens CA* -> Remove |
| **iPhone / iPad** | Settings -> General -> VPN & Device Management -> *Drone Survey phone lens CA* -> Remove Profile -> Remove |
| **this computer** | Win+R -> `certmgr.msc` -> **Trusted Root Certification Authorities** -> **Certificates** -> right-click *Drone Survey phone lens CA* -> **Delete** -> **Yes**; then close every Chrome/Edge window (or open `chrome://restart`) |

On this computer the same removal is one line in a Command Prompt - no admin
rights, because the certificate belongs to your user account:

```
certutil -user -delstore Root "Drone Survey phone lens CA"
```

`certutil -user -store Root "Drone Survey phone lens CA"` prints it while it is
installed and answers `Object was not found` afterwards. Deleting `certs/` by hand
is fine too - the next `--https` start makes a new authority, so each device then
has to remove the old certificate and install the new one.

The model link lives in `TM_MODEL_URL` in `.env`, and this project already has
one (see [the model section](#the-model-the-lens-uses) below), so the page opens
straight into the camera. To use a different one, train it at
[teachablemachine.withgoogle.com/train/image](https://teachablemachine.withgoogle.com/train/image),
press **Train**, then **Export the model -> Upload my model** and paste the link on
the page. It is checked on the computer before it is used - a typo or an
unpublished model is refused with a sentence saying what to do - and then kept as
`TM_MODEL_URL`, so it only has to be pasted once.

Phones get the **phone lens and nothing else**. Starting a flight, changing settings, the gallery and the stored photos all answer only on this computer - even a phone holding the key gets a short "that page stays on the computer" page. The camera runs continuously: point the phone and the name under the picture keeps up by itself, about four times a second. If the phone has more than one camera, a **Camera** menu appears under the picture - pick one and the page remembers it next visit.
The address now ends in `?k=...`: that is the key. A phone opens the lens page with it once, and the server swaps it for a cookie and redirects to plain `/lens`, so it does not sit in the address bar or in the browser history. The key lives in `.env` as `LENS_TOKEN`; delete that line to get a new one on the next start.

The recogniser (`webui/vendor/`) and the model files are both served by this
app, so the phone needs no internet at all. The first time a model link is used
its files are copied from Google into `lens_models/` beside the app (a few
megabytes per model); after that the page loads them from here, even on a field
trip with no signal. Pasting the same link again replaces the copy, which is how
a re-trained model is picked up. Deleting `lens_models/` is harmless - the next
use downloads it again.

- **Nothing is saved unless you tap Save to survey**, and a sighting needs a
  position. Photos are kept in `captured_photos/` as `..._lens.jpg` and the row
  goes into `sightings` with the waypoint name `Phone lens`, so a phone find sits
  in the same **Sightings** list as the aerial ones.
- **If the internet is down, the sighting still waits for you.** The photo is
  kept and one small record goes into `pending_sightings/`; the app retries by
  itself every 30 seconds (and on the next save) until Supabase takes the row.
  A retry first asks whether that photo file already has a row, and reuses the
  photo the first attempt uploaded, so a reply that was lost on the way back
  cannot become a second row or a stuck sighting. Nothing is sent in dry run,
  and the queue survives closing the app.
- The model's class names become the species name in the database; the coloured
  tag (plant / animal / none) is worked out from the name, only for that column.

The name is not repainted on every frame. A class has to be the model's best
guess, at least 35% sure, in **three of the last five frames**, and must lead
the name already on screen by more than one frame, before it takes over. So a
single odd frame - or two classes alternating frame by frame - cannot make the
answer flicker. A scene with nothing recognisable settles on
**Not sure** instead of guessing, and only a name that is on screen can be
saved.

---

## The model the lens uses

Two classifiers are trained and published, and the lens runs **both at the same
time** - there is no switch to pick one:

- <https://teachablemachine.withgoogle.com/models/fkRq0WVDv/> - nine classes, the Redmond set below
- <https://teachablemachine.withgoogle.com/models/caTNiLvvO/> - twelve classes, the earlier birds-and-flowers set

`TM_MODEL_URL` in `.env` holds both links, separated by a comma; one link still
works on its own. The phone loads every model on the list, gives each picture to
all of them, and shows whichever class any model is most sure about - so a model
that does not know something cannot overrule the one that does. Each extra model
is one more download the first time the link is used, so keep the list to the
models you need. Both are then served from `lens_models/` by this app, so the
phone, the computer and the recogniser itself (`webui/vendor/`) need no CDN and
no internet.

Nine classes, 224 px photos - the common wildlife and native trees of Redmond,
Washington:

| birds | animal | trees | the catch-all |
|---|---|---|---|
| American Crow, Mallard Duck, Great Blue Heron, Anna's Hummingbird, Black-Capped Chickadee | Eastern Gray Squirrel | Bigleaf Maple, Douglas Fir | Other |

**Other** is there on purpose. A model trained only on birds, trees and animals
has to call everything one of those, so a bench, a car or a phone held over a
desk becomes a confident "Bigleaf maple". A catch-all class gives the model
somewhere to put "none of these", and the page shows that answer plainly instead
of inventing a species. This set has no **Human** class, so a person in frame
lands in whichever class is nearest - point the lens at what you are surveying.

To train a new version, use
[teachablemachine.withgoogle.com/train/image](https://teachablemachine.withgoogle.com/train/image)
with one folder per class, press **Train**, then **Export the model -> Upload my
model** and paste the new link on the `/lens` page - that rewrites
`TM_MODEL_URL` for you.

If you ever want the training photos back, `tools/fetch_pictures.py` still
recreates them from Wikimedia Commons - one folder per class, 80 photos each,
with `pictures/CREDITS.md` naming every photographer and licence. Nothing is
downloaded unless you run it:

```bash
python tools/fetch_pictures.py                   # every class, 80 each
python tools/fetch_pictures.py --only "Mallard Duck"   # one class only
python tools/fetch_pictures.py --report          # what is on disk, fetches nothing
python tools/fetch_pictures.py --classes mine.json   # a different class list
```

The class list is data, not code: `pictures_classes.json` holds one entry per
folder - its name, the Commons categories and searches to use, and the patterns
that refuse the wrong subject. Building a model about other species means
editing that file (or passing `--classes`), and nothing else.

Turning the photos comes next, so the model learns the subject instead of the
camera angle. It runs offline and needs Pillow (`pip install -r
requirements-dev.txt`):

```bash
python tools/augment_pictures.py        # 0/90/180/270 into pictures/_rotated
python tools/augment_pictures.py --zip  # plus pictures-rotated.zip for TM
```

The turned copies live in `pictures/_rotated/<class>/`, a folder the fetcher and
the zip maker skip because the name starts with `_`, so re-fetching never mixes
them. Running it twice leaves finished copies alone; `--force` redoes them.

---

## Make a Windows .exe (no Python needed)

Already built? Open `dist\DroneSurvey\DroneSurvey.exe`. To give the app to someone
else, **zip the whole `dist\DroneSurvey` folder** - the `.exe` needs `_internal`
next to it. To give someone the *source* instead, run **`make_share_zip.bat`**: it
packs the code, UI, docs and rehearsal harness into one zip and refuses to include
`.env`, API keys, photos, logs, `dist\`, `build\` or the virtual environment.

To build it yourself, double-click **`build_exe.bat`**. It installs PyInstaller,
draws the icon and produces:

```
dist\DroneSurvey\
    DroneSurvey.exe      <- double-click this
    _internal\           <- the Python runtime and libraries
```

The first run creates these next to the `.exe`, so they survive updates:

| created | what it is |
|---|---|
| `.env` | a copy of `.env.example` - open it in Notepad, add your Gemini and Supabase keys, restart the app |
| `captured_photos\` | every photo the mission takes |
| `sample_photos\` | drop real photos here to see true identifications in mock mode |

Details worth knowing:

- The bundle includes MAVSDK, so **real drone mode works from the .exe** too, not
  just mock mode.
- It is a folder build rather than one giant self-extracting file: it starts in a
  couple of seconds instead of unpacking ~60 MB to a temp folder every launch.
- Windows will warn about an unsigned program the first time ("Windows protected
  your PC"). Choose **More info -> Run anyway**, or build it yourself so you know
  where it came from.
- The build takes several minutes because PyInstaller has to trace Google, gRPC
  and MAVSDK. Afterwards the app itself is ~60 MB on disk.
- The build does **not** put your `.env` inside the folder, and the first run
  makes a blank one. If you copied your own keys into `dist\DroneSurvey\.env` to
  fly straight away, **delete that file before you zip the folder for someone
  else** - it contains your Gemini and Supabase keys.

---

## 1. Install

The launchers above do all of this for you on first run. To do it by hand:

```bash
# from this folder
python -m venv .venv

# Windows (PowerShell / Git Bash)
.venv\Scripts\activate

pip install -r requirements.txt
```

`requirements.txt` pins `mavsdk<4` on purpose: MAVSDK 3.x uses the classic
`drone.action.arm()` API that pairs with PX4/ArduPilot SITL on port 14540. If you
already installed the newer MAVSDK 4, `drone.py` detects it and uses its API
instead - nothing for you to change.

## 2. Supabase (photos + findings)

1. Open your project at <https://supabase.com/dashboard>.
2. Go to **SQL Editor -> New query**, paste everything from
   [`supabase_setup.sql`](supabase_setup.sql), press **Run**.
   That creates the `drone-photos` bucket (public) and the `sightings` table
   with the policies this app needs.
3. Make sure your `.env` has the project URL and the publishable key
   (**Project Settings -> API keys**).

The table it creates:

| column | meaning |
|---|---|
| `species_name` | what Gemini identified, e.g. `Common oak (Quercus robur)` |
| `description` | one short sentence about the photo |
| `category` | `plant`, `animal` or `none` |
| `photo_url` | public link to the photo in the bucket |
| `photo_file` | local file name of the photo |
| `latitude`, `longitude`, `altitude_m` | where the drone was |
| `waypoint_name` | which stop of the route |
| `captured_at` | time stamp (filled by the database) |

> ⚠️ The generated policies are **demo policies**: anyone with the publishable
> key can insert and read rows. Perfect for a learning project - replace them
> with user-based rules before storing anything you care about.

## 3. Gemini key

Get one at <https://aistudio.google.com/apikey> and put it in `.env` as
`GEMINI_API_KEY`. The model name is configurable with `GEMINI_MODEL`
(default `gemini-2.5-flash`).

## 4. Check everything before flying

```bash
python main.py --check
```

It tests, without flying: the drone connection, the camera setup, your Gemini
key, and a full photo -> Gemini -> JSON round trip, plus the Supabase bucket and
table. Every check prints `PASS` or `FAIL` with the exact fix.


`python main.py --test-all` is the wider one: it compiles every Python file, asks
every tool for its `--help`, runs `tools/test_commands_doc.py` and
`tools/test_lens.py`, and reads the published model. It writes nothing at all -
no photos, zips, logs or caches - so there is nothing to delete afterwards.

## 5. First flight - mock mode (no hardware)

```bash
python main.py --dry-run     # flies and identifies, writes nothing to Supabase
python main.py               # the real thing, including Supabase uploads
```

Want more interesting identifications? Drop real photos (a flower, a bird, a
tree) into a `sample_photos/` folder and mock mode will send those to Gemini
instead of the drawn test pictures.

## 6. Flying a real drone

Set the two drone lines in `.env`:

```
DRONE_MODE=real
DRONE_CONNECTION=udp://:14540
```

Ready-made connection strings (`python main.py --list-connections`):

| you want to fly | `DRONE_CONNECTION` |
|---|---|
| PX4 simulator (SITL) | `udp://:14540` |
| ArduPilot simulator / Mission Planner | `udp://:14550` |
| drone or companion computer over Wi-Fi | `udp://192.168.1.50:14550` |
| USB cable or telemetry radio (Windows) | `serial://COM3:57600` |

Anything else MAVSDK understands works too (`tcp://`, `udpin://`, `udpout://`). The
short `udp://` spelling is translated for you: an empty host (`udp://:14540`)
becomes a listener, and a host (`udp://192.168.1.50:14550`) becomes an outgoing
connection.

Test it before takeoff, because this checks the link and the GPS but never spins
a motor:

```bash
python main.py --check
```

**Photos from real hardware.** Real mode needs a camera command that saves a
file; the app waits for the file and then does exactly what mock mode does. Add
one of these to `.env`:

```
# Raspberry Pi camera
CAMERA_CAPTURE_COMMAND=rpicam-still --nopreview -o {output} --timeout 1500
# Canon/Nikon DSLR through gphoto2
CAMERA_CAPTURE_COMMAND=gphoto2 --capture-image-and-download --force-overwrite --filename {output}
```

If your camera is triggered by the drone's own gimbal instead, take the photo
with your normal app and point `PHOTO_DIR` at the folder it writes to.

**First real flight checklist**

- Propellers off, drone on the bench: run `python main.py --check`.
- Waypoints in `.env` are `latitude,longitude,height_above_takeoff,name`.
  Heights are **above the takeoff point**, and the app adds the drone's own
  altitude-above-sea-level so MAVSDK gets the absolute altitude it wants.
- Start in an open field, keep the first route small (one or two waypoints,
  10-15 m high), and stay well inside the legal altitude and distance limits
  for your country.
- Only one program may use the drone's port at a time. Close QGroundControl /
  Mission Planner before connecting.
- Keep the transmitter (RC) in your hands. Every flight ends with an automatic
  `land`, and a landing is also commanded if anything raises an error mid-flight
  - but a pilot on the sticks is the real safety net.

**Prove the flight code in a simulator first.** A simulator (SITL) is a real
autopilot running on your computer: the app talks to it exactly as it would to a
drone, so you can find problems with props off and nothing to crash. Two tools
do this, and both drive the same `RealDrone` code the mission uses:

| tool | what it proves |
|---|---|
| `python tools/sitl_check.py tcp://127.0.0.1:5760` | connect, GPS health, arm, take off, fly to one point, land |
| `python tools/sitl_flight_test.py tcp://127.0.0.1:5760 all` | the whole mission: takeoff, every waypoint, one photo per waypoint, the upload, the saved coordinates, RTL home - then a second run that presses **Stop** in mid-air and checks the drone lands instead of hanging there |

The second one needs `pip install -r requirements-dev.txt` (it plays the part of
your ground station). Point either tool at your simulator:

```bash
# ArduPilot SITL
python tools/sitl_check.py tcp://127.0.0.1:5760
python tools/sitl_flight_test.py tcp://127.0.0.1:5760 all

# PX4 SITL (the port the app uses by default)
python tools/sitl_check.py udp://:14540
```

To fly the app's whole mission against that simulator without a Gemini or
Supabase request, add `--sim-only` (or tick **Simulator only** on the Fly tab).
It still arms, flies the route and saves one photo per waypoint in
`captured_photos/`, but every photo is labelled **Not identified** and the
mission makes no Gemini or Supabase request:

```bash
python main.py --mode real --connection udp://:14540 --sim-only
```

It refuses a connection that is not a simulator on this computer
(`udp://:14540` for PX4, or a `tcp://127.0.0.1:...` link for ArduPilot), so
leaving a real drone's address in `.env` cannot turn it into an accidental
real flight.

If the simulator's home point is far from your route, press **Move drone to
waypoint 1** on the Fly tab with **Simulator only** on. The drone would
otherwise spend minutes flying to the first waypoint. PX4 keeps the position
it learned at startup and cannot be moved while it runs, so the app starts the
PX4 container again with waypoint 1 as its home (`sim.py`); the drone is
standing there about 20 seconds later. QGroundControl 5.1.5 on Windows does
not recover its UDP link by itself after PX4 restarts, so the app also closes
and opens QGroundControl again when it was running.

Exit code 0 and a `PASS` line per check means the real flight path works. Two
things to know:

- **MAVSDK speaks MAVLink 2**, so the autopilot must be reasonably current
  (PX4 1.9 or newer, ArduPilot 4.0 or newer). Against a 2015-era simulator the
  telemetry works but commands are silently ignored - the app reports
  `The drone refused to arm ... TIMEOUT`.
- **ArduPilot only takes off in GUIDED mode**, and MAVSDK has no way to change
  flight mode. Select GUIDED in QGroundControl / Mission Planner before flying;
  `sitl_flight_test.py` does that for you, which is why it needs pymavlink.
  PX4 takes off from its normal mode, so nothing extra is needed there.

This project has been taken through both scenarios against a real ArduPilot
Copter autopilot (SITL, built from source, ArduPilot 4.x, MAVSDK 3.17):
`full flight: 10/10 checks passed` and `abort: 4/4 checks passed`, exit code 0.
Takeoff, the flight out to each waypoint, the photo and the Gemini
identification, the Supabase upload with the saved coordinates, RTL home and
the Stop-then-land path all work against an actual autopilot - not just against
the mock.

Two things that only a real autopilot reveals, and that the code now handles:

- **A takeoff sent in the same instant as the arm is accepted and then never
  climbs.** The app waits for the arm, then watches the altitude and retries
  once, instead of trusting the acknowledgement.
- **Reading the position by opening a new telemetry stream every time eventually
  stops updating**, and a frozen altitude looks exactly like a drone that will
  not move: the return-to-launch "hung" at 12 m until touchdown timed out, while
  the aircraft had in fact flown home and landed. The app now keeps one
  subscription for the whole flight and refuses to hand back a value older than
  five seconds, so a dead link is reported as a dead link.

If your simulator only offers a single TCP MAVLink port (ArduPilot's `SERIAL0`
refuses a second client), `sitl/router.py` splits it: the simulator connects to
the router and the app gets `tcp://127.0.0.1:5770` while the test's ground
station gets `tcp://127.0.0.1:5771`.

## 7. Files in this project

| file | what it does |
|---|---|
| [`main.py`](main.py) | the terminal front end: flags, printing, exit codes |
| [`webapp.py`](webapp.py) | the browser front end: local web server, live updates, gallery |
| [`lens.py`](lens.py) | the phone lens: checks the Teachable Machine link, checks the photo, saves the sighting |
| [`update.py`](update.py) | the update check and install: reads `UPDATE_URL`, works from source and from the .exe |
| `VERSION` | the one line the update check compares against |
| [`access.py`](access.py) | who may open the app: the key, the lens-only rule and the security headers |
| `webui/lens.html` / `lens.js` / `lens.css` | the phone page: live camera or shutter, name underneath, model setup box |
| `webui/vendor/` | TensorFlow.js and the Teachable Machine library, served locally (~1.7 MB) |
| `lens_models/` | the model files copied from Teachable Machine the first time a link is used, so the lens needs no internet |
| `pending_sightings/` | sightings found without internet, waiting to upload - each file is deleted as Supabase takes its row |
| [`outbox.py`](outbox.py) | that waiting list: stage a sighting, retry it, never insert it twice |
| [`tools/test_lens.py`](tools/test_lens.py) | checks the lens, the link handling and saving, without a real model |
| [`tools/fetch_pictures.py`](tools/fetch_pictures.py) | recreates `pictures/<class>/` from Wikimedia Commons, with credits - nothing downloads until you run it |
| [`tools/picture_rules.py`](tools/picture_rules.py) | the "is this photo really that class" rules `fetch_pictures.py` uses |
| [`mission.py`](mission.py) | the flight itself: connect, take off, per waypoint capture/identify/store, land - shared by both front ends |
| `webui/` | the page you see in the browser (`index.html`, `style.css`, `app.js`) |
| `start_app.bat` | double-click launcher for running from source |
| `sim.py` | `Move drone` on the Fly tab: restarts PX4 with waypoint 1 as home, and restarts QGroundControl so it reconnects |
| `tools/start_qgc.ps1` | opens QGroundControl once, or closes and opens it again with `-Restart` |
| `make_share_zip.bat` / `tools/make_share_zip.py` | packages the shareable files into one zip - never `.env`, keys, logs or build output |
| `paths.py` | where `.env` and photos live (works in the source tree and in the `.exe`) |
| `build_exe.bat` / `DroneSurvey.spec` | build the standalone Windows app |
| `commands.txt` | every command in one place - run the app, check it, fly the sim, build, share |
| `tools/test_commands_doc.py` | checks that every command in `commands.txt` still runs `--help`, so the cheat sheet cannot go stale |
| `tools/make_icon.py` / `assets/drone.ico` | the app icon, drawn with no extra libraries |
| `requirements-build.txt` | PyInstaller, only needed when building the `.exe` |
| [`drone.py`](drone.py) | `MockDrone` and `RealDrone` behind one interface (the mock/real switch) |
| `tools/sitl_check.py` | one-waypoint rehearsal of the real-drone code against a simulator |
| `tools/sitl_flight_test.py` | full simulator rehearsal: takeoff, waypoints, photos, RTL and Stop |
| `tools/sitl_camera.py` | stand-in camera command for that rehearsal |
| `sitl/router.py` | splits one simulator MAVLink port so the app and the rehearsal can both connect |
| `requirements-dev.txt` | pymavlink, only needed for the simulator rehearsal |
| [`camera.py`](camera.py) | mock photos drawn in pure Python, your `sample_photos/`, or a real camera command |
| [`vision.py`](vision.py) | Gemini call with a JSON schema so the answer is always parseable |
| [`storage.py`](storage.py) | Supabase upload + insert, with beginner-friendly error messages |
| [`config.py`](config.py) | reads and validates `.env` |
| [`supabase_setup.sql`](supabase_setup.sql) | one-time Supabase setup |
| [`.env`](.env) | your keys and settings (never commit this file) |
| `captured_photos/` | every photo the mission took, saved locally too |

## 8. Troubleshooting

| message | fix |
|---|---|
| `No drone answered on udp://:14540` | the drone/simulator is not running, the port is wrong, or another app (QGroundControl) holds it. Run `python main.py --check`. |
| `The drone refused to arm` | no GPS fix yet, or pre-flight checks (compass/battery/RC) failed. Move to open sky and retry. |
| `The autopilot armed, but refused to take off` | ArduPilot needs GUIDED mode: pick GUIDED in QGroundControl or Mission Planner. PX4 takes off from its usual mode. |
| `The Supabase storage bucket ... is not reachable` | run `supabase_setup.sql`, or create a public bucket named `drone-photos`. |
| `Supabase is not answering ... PAUSED`, or `getaddrinfo failed` | a Free-plan project pauses after about a week without use, and its address stops resolving. Open <https://supabase.com/dashboard>, pick the project, press **Resume project**, wait a minute, then run `python main.py --check`. Nothing is lost. |
| `There is no table named 'sightings'` | run `supabase_setup.sql` in the SQL editor. |
| `blocked by Row Level Security` | same fix: `supabase_setup.sql` adds the policies. |
| `Gemini rejected the API key` | copy a fresh key into `GEMINI_API_KEY` in `.env`. |
| `The model ... is not available` | Google retired that name for your key. The app automatically steps down a list of current models - copy the name it used into `GEMINI_MODEL` in `.env` to silence the note. |
| Nothing identified (`Not identified`) | the test picture has no real plant in it. Add real photos to `sample_photos/`. |
| `... is not available for this key` | Google retired that model name for new keys. The app automatically uses a working model and prints which one - copy that name into `GEMINI_MODEL` in `.env` to silence the note. |
| `429 RESOURCE_EXHAUSTED` / "used up its free-tier quota" | the free plan allows 20 requests per day per model. It resets at midnight Pacific time, or add billing in AI Studio. The app skips to another model automatically. |
| The browser page says "Reconnecting…" | the black window running `webapp.py` was closed. Start `start_app.bat` again. |
| `high demand` / `503 UNAVAILABLE` | Google is briefly busy for that one model. The app retries and moves to another model automatically; just run it again if every model is busy. |
| The lens shows a button instead of live video | you are on the phone. Browsers give live video only to `https` pages (or `127.0.0.1`), so on `http` the button opens the phone's camera app; the answer is the same. On this computer the webcam runs live. |
| Saving says the sighting has nowhere to go on the map | a phone will not share its GPS with an `http` page. Set `DRY_RUN=true` in `.env` to save without a position, or save from this computer's `/lens` page. |
| "No UPDATE_URL is set" | the update check needs a link to a version file. Put it in `.env`, for example `UPDATE_URL=https://example.com/DroneSurvey-version.json`. |
| The lens says "no model" or "the model could not be loaded" | paste the link from **Export the model -> Upload my model** into the box on the page; the training page's own address is not a model link. |
| The lens names everything "Other" | the model only knows the classes from your picture folders, so a plant it was never trained on counts as "Other" - get closer, and retrain with more photos of that thing. |
| The phone asks for the camera and you tapped Block | reload the page, or open the site settings in the phone's browser and allow camera (and location, for saving). |

## 9. Updating the app

`VERSION` (a one-line file next to the app, and inside the .exe) says what this
copy is. `UPDATE_URL` in `.env` points at a small JSON file you can host anywhere
public - a GitHub release asset, a file on the school website:

```json
{ "version": "1.1.0", "url": "https://example.com/DroneSurvey-windows.zip",
  "sha256": "6f1c...", "notes": "the map has a search box now" }
```

Then either press **Setup** tab -> **Check for updates** -> **Install** in the
dashboard, or run `python main.py --update`. Nothing is downloaded unless that
JSON offers a newer version, and nothing is replaced until you confirm.

- The download must be a `.zip` containing the app, and its own `VERSION` must
  agree with the JSON; when `sha256` is given it must match. Otherwise nothing
  is touched.
- From source, the new files are copied over the old ones; `.env`, your photos
  and `.venv` are left alone, and you restart to use them.
- From the `.exe`, a running program cannot be overwritten on Windows, so the
  new copy is unpacked as `DroneSurvey-update`, and `finish-update.bat` swaps the
  folders the moment the window closes and starts the new version. The old
  folder stays as `DroneSurvey-old` until the next update replaces it.

### Publishing a version

Bump `VERSION`, run `build_exe.bat`, then:

```bash
python tools/make_release.py --base-url https://example.com/drone/ --notes "map search box"
```

That writes `dist/DroneSurvey-windows.zip` and `dist/version.json` (version, url,
`sha256`, notes). Upload the zip first, then the `version.json`, then set
`UPDATE_URL` in `.env` to the `version.json` address. The script refuses to run
while `dist/DroneSurvey/.env` exists, because a release must not carry your keys.

### The GitHub way, with this project's own addresses

The folder is a git repository whose `origin` is `austintinw-hash/drone-app`. Once
that repository exists and carries a release, the two addresses are fixed:

```
UPDATE_URL=https://github.com/austintinw-hash/drone-app/releases/latest/download/version.json
zip       =https://github.com/austintinw-hash/drone-app/releases/latest/download/DroneSurvey-windows.zip
```

`latest/download/...` always points at the newest release, so `UPDATE_URL` is
written once and never edited again. Steps for a new version:

1. Bump `VERSION` (say `1.1.0`) and run `build_exe.bat`.
2. ```bash
   python tools/make_release.py --base-url https://github.com/austintinw-hash/drone-app/releases/latest/download/ --notes "what changed"
   ```
3. On GitHub: **Releases -> Draft a new release**, tag it `v1.1.0`, attach
   `version.json` and `DroneSurvey-windows.zip`, and publish.
4. Check the address in a browser - the `version.json` link must show the JSON
   text, not a download page - then `python main.py --update`.

#### Or let GitHub do the building

Pushing a tag runs [`.github/workflows/release.yml`](.github/workflows/release.yml)
on a free Windows machine: it installs the same two requirement files, draws the
icon, runs PyInstaller, runs `tools/make_release.py`, and publishes the release
with both files already attached - no local build and no upload.

```bash
git add -A && git commit -m "what changed" && git push
git tag v1.1.1 && git push origin v1.1.1
```

The tag must match `VERSION` (`v1.1.1` for `1.1.1`) or the run stops before it
publishes anything. Watch it under **Actions -> Release**; each run also keeps
the two files as downloadable artifacts, and rerunning the same tag replaces the
release assets instead of failing.

The repository and its releases have to be **public**: a private one answers 404
to the updater. And a copy you hand out cannot carry `UPDATE_URL` (a release may
not contain `.env`), so whoever receives it sees "No update link set" until they
add that one line to their own `.env`.

## 10. Where to go next

- Add a new waypoint: edit `MISSION_WAYPOINTS` in `.env`, or pass
  `python main.py --waypoints "47.3977,8.5456,15,Pond"` for a one-stop mission.
- Change how the drone photographs (gimbal angle, altitude) - heights live in
  `MISSION_WAYPOINTS`, and the camera command is in `.env`.
- Log a summary to a file, or send yourself a message when a sighting is found.
- Move to a database you own: `storage.py` is the only file that talks to
  Supabase.
