# Mobile capture

The overview's product scope includes a mobile capture experience for iOS and Android. The MVP is web-first: the
homeowner and contractor apps work in mobile browsers and take photos directly. Native capture adds measured scans:

| Platform | Capture | Output the API imports | Status |
|---|---|---|---|
| iOS 17+ with LiDAR | Apple RoomPlan (parametric room capture) | `floorflow-roomplan-v1` JSON from [`ios/RoomPlanExport.swift`](ios/RoomPlanExport.swift); USDZ kept for viewing | Reference exporter; wrap it in a small SwiftUI app with `RoomCaptureView` |
| Android with ARCore Depth | Depth-based point accumulation | PLY point cloud | Notes in [`android/ARCORE.md`](android/ARCORE.md) |
| Any phone | Camera photos, guided video | JPEG/PNG, MP4/MOV | Works today in the web apps |

Uploads go to the same capture endpoints (`kind` = `roomplan` or `point_cloud`) with the user's sign-in link or staff
session. Scans start as "scanned" and are verified on site before a final proposal, as the overview requires.
