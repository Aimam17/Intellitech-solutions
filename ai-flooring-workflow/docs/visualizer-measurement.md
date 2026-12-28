# Visualizer, capture and measurement

## Capture methods and what they are good for (overview section 03)

| Input | Here | Measurement reliability | Scale status |
|---|---|---|---|
| Single photo | Floor found, previews rendered | Needs known scale or confirmed dimensions; one picture cannot measure a whole floor | `unscaled` until dimensions are entered |
| Guided video | Key frames for the visualizer | Not used to measure in the MVP (the overview advises against promising video-to-accurate-3D) | – |
| Room scan (RoomPlan on LiDAR iPhone/iPad; point cloud PLY) | Rooms, doors, heights imported | A good starting point; verify site dimensions | `scanned` |
| Scaled floor plan (PDF or image) | Rooms traced after the user marks a known length | Depends on the plan's accuracy and the calibration | `calibrated` |
| Customer-entered dimensions | Rectangles per room | Preliminary | `customer_measured` |
| Laser-verified dimensions | Site verification on a model version | Preferred for final estimates | `verified` |

## Photo visualizer

1. **Sanitize.** The upload is re-encoded without EXIF (no GPS or device data) and downscaled for processing.
2. **Segment the floor.** The default `ClassicSegmenter` smooths the photo, grows the floor region from seeds along
   the bottom of the frame with increasing colour tolerance, and cleans the mask; GrabCut is the fallback. Furniture,
   walls and openings stay outside the mask. `FLOORFLOW_SEGMENTER=sam2` sends the image to a self-hosted SAM 2 endpoint
   over HTTPS instead (approved as `sam2-self-hosted`); the rest of the pipeline is the same.
3. **Floor plane.** A quadrilateral fitted to the mask gives the perspective; users can correct it and give the visible
   floor size in feet so the texture is at real scale.
4. **Texture.** The product's authorized texture tiled at its real size, or a procedural stand-in drawn from the
   product's colour and real plank or tile dimensions: straight, diagonal, brick, herringbone and chevron planks; tile
   with grout; stone; carpet; epoxy with flakes.
5. **Render.** The texture is warped into the floor plane, shaded with the photo's own luminance so shadows and light
   stay, and blended inside the mask only. A before/after image goes into proposals.

Previews are labelled illustrative; colour is confirmed with physical samples. The white-label visualizer runs the same
pipeline without storing the photo.

## Plans, scans and the room model

* **Plans.** After calibration (two points and a length), walls are thresholded, interior regions become rooms, and
  outlines are simplified. Rooms are measured to the inner wall faces (wall-to-wall floor), which is what is installed.
* **RoomPlan.** The iOS reference exporter (`mobile/ios/RoomPlanExport.swift`) writes `floorflow-roomplan-v1` JSON:
  floor corners in metres, door widths, wall height. USDZ files are kept for viewing only.
* **Point clouds.** ASCII or binary little-endian PLY. RANSAC finds the floor plane; points near it are rasterized and
  the outline traced.
* **Editing.** The contractor editor drags corners, adds rooms, exclusions (islands, cabinets, hearths), doorways with
  or without transitions, zones (a different product inside a room), stairs and the existing floor; saving creates a
  new model version. Homeowners enter simple room sizes.
* **Outputs.** `takeoff.svg` (dimensioned 2D drawing), `model.gltf` (floors with plank-scaled UVs, exclusions, walls),
  and the metrics used by the estimate.

## Verification

`POST /models/{id}/verify` records the measured area per room, the method (laser, tape, site scan) and site
conditions (moisture, subfloor, leveling, existing floor). The deviation between the model and the verified areas
decides whether the model becomes `verified` (within `FLOORFLOW_MEASUREMENT_TOLERANCE`, 5% by default). Pilot metrics
compare these deviations across jobs for the launch gate.
