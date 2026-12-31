import Foundation
import ImageIO
import Vision

func fail(_ value: String) {
    let data = try! JSONSerialization.data(withJSONObject: ["ok": false, "error": value])
    FileHandle.standardOutput.write(data)
}

let input = FileHandle.standardInput.readDataToEndOfFile()
guard !input.isEmpty, let source = CGImageSourceCreateWithData(input as CFData, nil),
      let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
    fail("invalid_image")
    exit(0)
}
let request = VNDetectFaceLandmarksRequest()
do {
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
} catch {
    fail("vision_failed")
    exit(0)
}
guard let faces = request.results else {
    fail("no_face")
    exit(0)
}
if faces.isEmpty { fail("no_face"); exit(0) }
if faces.count != 1 { fail("multiple_faces"); exit(0) }
guard let face = faces.first, let landmarks = face.landmarks,
      let leftEye = landmarks.leftEye, let rightEye = landmarks.rightEye,
      let outerLips = landmarks.outerLips else {
    fail("landmarks_unavailable")
    exit(0)
}
func dimensions(_ region: VNFaceLandmarkRegion2D) -> (width: Double, height: Double) {
    let xs = region.normalizedPoints.map { Double($0.x) }
    let ys = region.normalizedPoints.map { Double($0.y) }
    guard let minX = xs.min(), let maxX = xs.max(), let minY = ys.min(), let maxY = ys.max() else {
        return (0, 0)
    }
    return (maxX - minX, maxY - minY)
}
func eyeRatio(_ region: VNFaceLandmarkRegion2D) -> Double {
    let box = dimensions(region)
    return box.width > 0 ? box.height / box.width : 0
}
func lipCornerLift(_ region: VNFaceLandmarkRegion2D) -> Double {
    let points = region.normalizedPoints.map { Double($0.y) }
    let xs = region.normalizedPoints.map { Double($0.x) }
    guard points.count >= 8, let left = xs.min(), let right = xs.max(), right > left else { return 0 }
    let center = (left + right) / 2
    let edgeYs = region.normalizedPoints.enumerated().filter { index, point in
        let x = Double(point.x)
        return abs(x - left) < 0.06 || abs(x - right) < 0.06
    }.map { Double($0.element.y) }
    let centerYs = region.normalizedPoints.enumerated().filter { _, point in
        abs(Double(point.x) - center) < (right - left) * 0.16
    }.map { Double($0.element.y) }
    guard !edgeYs.isEmpty, !centerYs.isEmpty else { return 0 }
    return (edgeYs.reduce(0, +) / Double(edgeYs.count)) - (centerYs.reduce(0, +) / Double(centerYs.count))
}
let lipsBox = dimensions(outerLips)
let mouthOpen: Double
if let inner = landmarks.innerLips, lipsBox.width > 0 {
    mouthOpen = dimensions(inner).height / lipsBox.width
} else {
    mouthOpen = 0
}
let metrics: [String: Double] = [
    "face_confidence": Double(face.confidence),
    "left_eye_height_ratio": eyeRatio(leftEye),
    "right_eye_height_ratio": eyeRatio(rightEye),
    "mouth_open_ratio": mouthOpen,
    "lip_corner_lift": lipCornerLift(outerLips)
]
let response: [String: Any] = ["ok": true, "metrics": metrics]
let data = try JSONSerialization.data(withJSONObject: response)
FileHandle.standardOutput.write(data)
