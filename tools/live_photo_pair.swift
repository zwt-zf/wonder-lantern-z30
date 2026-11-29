// macOS companion to live_photo_export.py. Input is a zero-based H.264 MP4.
import Foundation
import AVFoundation
import ImageIO
import CoreMedia

func failure(_ message: String) -> NSError {
    NSError(domain: "Z30LivePhoto", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
}

func pair() throws {
    let a = CommandLine.arguments
    guard a.count == 6, let value = Int64(a[4]), let scale = Int32(a[5]), scale > 0 else {
        throw failure("Expected clip, cover, output directory, time numerator and denominator.")
    }
    let dir = URL(fileURLWithPath: a[3], isDirectory: true)
    let identifier = UUID().uuidString
    let keyTime = CMTime(value: value, timescale: scale)
    guard let image = CGImageSourceCreateWithURL(URL(fileURLWithPath: a[2]) as CFURL, nil),
          let jpeg = CGImageDestinationCreateWithURL(dir.appendingPathComponent("Z30.jpg") as CFURL,
                                                     "public.jpeg" as CFString, 1, nil) else {
        throw failure("Cannot create cover.")
    }
    CGImageDestinationAddImageFromSource(jpeg, image, 0,
        [kCGImagePropertyMakerAppleDictionary as String: ["17": identifier]] as CFDictionary)
    guard CGImageDestinationFinalize(jpeg) else { throw failure("JPEG write failed.") }

    let asset = AVURLAsset(url: URL(fileURLWithPath: a[1]))
    let reader = try AVAssetReader(asset: asset)
    let writer = try AVAssetWriter(outputURL: dir.appendingPathComponent("Z30.mov"), fileType: .mov)
    let id = AVMutableMetadataItem()
    id.identifier = .quickTimeMetadataContentIdentifier
    id.value = identifier as NSString
    id.dataType = kCMMetadataBaseDataType_UTF8 as String
    writer.metadata = [id]
    var tracks: [(AVAssetReaderTrackOutput, AVAssetWriterInput)] = []
    for track in asset.tracks where track.mediaType == .audio || track.mediaType == .video {
        guard let first = track.formatDescriptions.first else { throw failure("Missing track format.") }
        let input = AVAssetWriterInput(mediaType: track.mediaType, outputSettings: nil,
                                       sourceFormatHint: (first as! CMFormatDescription))
        if track.mediaType == .video { input.transform = track.preferredTransform }
        let output = AVAssetReaderTrackOutput(track: track, outputSettings: nil)
        guard reader.canAdd(output), writer.canAdd(input) else { throw failure("Unsupported media track.") }
        reader.add(output)
        writer.add(input)
        tracks.append((output, input))
    }
    let key = "com.apple.quicktime.still-image-time"
    let spec = [kCMMetadataFormatDescriptionMetadataSpecificationKey_Identifier as String: "mdta/" + key,
                kCMMetadataFormatDescriptionMetadataSpecificationKey_DataType as String: kCMMetadataBaseDataType_SInt8 as String]
    var description: CMMetadataFormatDescription?
    guard CMMetadataFormatDescriptionCreateWithMetadataSpecifications(allocator: kCFAllocatorDefault,
            metadataType: kCMMetadataFormatType_Boxed, metadataSpecifications: [spec] as CFArray,
            formatDescriptionOut: &description) == noErr else { throw failure("Metadata format failed.") }
    let metadata = AVAssetWriterInput(mediaType: .metadata, outputSettings: nil, sourceFormatHint: description)
    let adaptor = AVAssetWriterInputMetadataAdaptor(assetWriterInput: metadata)
    guard writer.canAdd(metadata) else { throw failure("Cannot add cover timing.") }
    writer.add(metadata)
    guard writer.startWriting(), reader.startReading() else { throw failure("Could not start media copy.") }
    writer.startSession(atSourceTime: .zero)
    let marker = AVMutableMetadataItem()
    marker.keySpace = .quickTimeMetadata
    marker.key = key as NSString
    marker.value = NSNumber(value: Int8(0))
    marker.dataType = kCMMetadataBaseDataType_SInt8 as String
    let range = CMTimeRange(start: keyTime, duration: CMTimeMinimum(CMTime(value: 1, timescale: 600),
                                                                   CMTimeSubtract(asset.duration, keyTime)))
    guard adaptor.append(AVTimedMetadataGroup(items: [marker], timeRange: range)) else {
        throw failure("Could not write selected frame time.")
    }
    metadata.markAsFinished()
    let group = DispatchGroup()
    for (output, input) in tracks {
        group.enter()
        input.requestMediaDataWhenReady(on: DispatchQueue(label: UUID().uuidString)) {
            while input.isReadyForMoreMediaData {
                guard let sample = output.copyNextSampleBuffer() else {
                    input.markAsFinished()
                    group.leave()
                    return
                }
                if !input.append(sample) {
                    fputs("Track copy failed.\n", stderr)
                    exit(1)
                }
            }
        }
    }
    guard group.wait(timeout: .now() + 90) == .success, reader.status == .completed else {
        writer.cancelWriting()
        throw failure("Incomplete source track copy.")
    }
    let finished = DispatchSemaphore(value: 0)
    writer.finishWriting { finished.signal() }
    guard finished.wait(timeout: .now() + 30) == .success, writer.status == .completed else {
        throw writer.error ?? failure("Could not finalize MOV.")
    }
}

do { try pair() } catch { fputs("\(error.localizedDescription)\n", stderr); exit(1) }
