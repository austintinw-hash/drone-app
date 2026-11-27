Put real photos in this folder to make mock mode interesting.
================================================================

In mock mode (DRONE_MODE=mock) the app has no camera, so it needs a picture
from somewhere. It looks here first:

  * if this folder contains any .png / .jpg / .jpeg / .webp file, mock mode
    reuses them, one per waypoint, cycling through the list;
  * if this folder is empty, the app draws a synthetic test image in Python
    (a sky, a field and a pretend flower). Gemini will honestly report
    "Not identified" for those.

So the quickest way to see real species identifications without a drone:

  1. save a photo of a plant or an animal here, e.g. oak-leaves.jpg
  2. run:  python main.py --dry-run

The photos taken during a mission are also copied into captured_photos/, so
you always keep a local copy of everything that was uploaded.
