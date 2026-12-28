// FloorFlow RoomPlan exporter (reference implementation).
//
// Converts a RoomPlan `CapturedRoom` (iOS 17+, LiDAR iPhone or iPad) into the `floorflow-roomplan-v1` JSON that
// POST /homeowner/projects/{id}/captures and POST /tenants/{t}/projects/{id}/captures import (kind "roomplan").
// Units are metres; floor corners are (x, z) on the floor plane in world space. Upload the USDZ export as well if
// you want it kept with the capture for viewing; only the JSON is measured.
//
// Scans are a starting point: the platform marks them "scanned", and a contractor verifies dimensions on site
// before any final proposal.

import Foundation
import RoomPlan
import simd

struct FloorFlowRoomPlanExport: Encodable {
    struct Opening: Encodable { let width_m: Double }
    struct Floor: Encodable {
        let name: String
        let corners: [[Double]]
        var doors: [Opening]
        var openings: [Opening]
        let wall_height_m: Double
    }
    struct Device: Encodable { let lidar: Bool; let model: String }

    let format = "floorflow-roomplan-v1"
    let captured_at: String
    let device: Device
    var floors: [Floor]
}

enum FloorFlowExportError: Error { case noFloors }

@available(iOS 17.0, *)
func floorflowExport(_ room: CapturedRoom, roomNames: [String] = []) throws -> Data {
    // Wall height: the tallest wall in the capture (RoomPlan dimensions are width x height x depth).
    let wallHeight = Double(room.walls.map { $0.dimensions.y }.max() ?? 2.44)

    var floors: [FloorFlowRoomPlanExport.Floor] = []
    var centroids: [SIMD2<Float>] = []
    for (i, surface) in room.floors.enumerated() {
        // polygonCorners are in the surface's local space; the transform places them in world space.
        let world = surface.polygonCorners.map { c -> SIMD2<Float> in
            let p = surface.transform * SIMD4<Float>(c.x, c.y, c.z, 1)
            return SIMD2<Float>(p.x, p.z)
        }
        guard world.count >= 3 else { continue }
        centroids.append(world.reduce(.zero, +) / Float(world.count))
        floors.append(.init(name: i < roomNames.count ? roomNames[i] : "Room \(i + 1)",
                            corners: world.map { [Double($0.x), Double($0.y)] },
                            doors: [], openings: [], wall_height_m: wallHeight))
    }
    guard !floors.isEmpty else { throw FloorFlowExportError.noFloors }

    // Attach each door and opening to the nearest floor (by centroid), for baseboard gaps and transitions.
    func nearest(_ t: simd_float4x4) -> Int {
        let p = SIMD2<Float>(t.columns.3.x, t.columns.3.z)
        return centroids.indices.min { simd_distance(centroids[$0], p) < simd_distance(centroids[$1], p) } ?? 0
    }
    for door in room.doors { floors[nearest(door.transform)].doors.append(.init(width_m: Double(door.dimensions.x))) }
    for opening in room.openings { floors[nearest(opening.transform)].openings.append(.init(width_m: Double(opening.dimensions.x))) }

    let export = FloorFlowRoomPlanExport(
        captured_at: ISO8601DateFormatter().string(from: Date()),
        device: .init(lidar: RoomCaptureSession.isSupported, model: deviceModel()),
        floors: floors)
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    return try encoder.encode(export)
}

private func deviceModel() -> String {
    var info = utsname()
    uname(&info)
    return withUnsafeBytes(of: &info.machine) { String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self) }
}
