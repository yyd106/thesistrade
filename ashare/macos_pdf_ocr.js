// Render one page and recognize its text using macOS frameworks. No network calls.
ObjC.import("AppKit");
ObjC.import("PDFKit");
ObjC.import("Vision");

function run(args) {
    const number = Number(args[1]);
    const doc = $.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(args[0]));
    if (doc.isNil() || doc.isLocked || !Number.isInteger(number) || number < 1 || number > Number(doc.pageCount)) {
        throw Error("PDF page unavailable");
    }
    const page = doc.pageAtIndex(number - 1);
    const image = page.thumbnailOfSizeForBox($.CGSizeMake(2048, 2048), 1);
    const bitmap = $.NSBitmapImageRep.imageRepWithData(image.TIFFRepresentation);
    if (bitmap.isNil() || !bitmap.pixelsWide || !bitmap.pixelsHigh) {
        throw Error("PDF render failed");
    }
    const req = $.VNRecognizeTextRequest.alloc.init;
    req.recognitionLevel = 0; // VNRequestTextRecognitionLevelAccurate
    req.recognitionLanguages = $(["zh-Hans", "zh-Hant", "en-US"]);
    req.usesLanguageCorrection = false;
    const handler = $.VNImageRequestHandler.alloc.initWithCGImageOptions(bitmap.CGImage, $.NSDictionary.dictionary);
    const error = Ref();
    if (!handler.performRequestsError($([req]), error) || req.results.isNil()) {
        throw Error("Local Vision recognition failed");
    }
    const results = req.results;
    if (results.count > 1000) throw Error("Page result exceeds limit");
    const lines = [];
    for (let i = 0; i < results.count; i++) {
        const line = results.objectAtIndex(i).topCandidates(1).firstObject;
        if (line.isNil()) throw Error("Missing recognition candidate");
        const text = ObjC.unwrap(line.string);
        if (text.length > 4096) throw Error("Recognition line exceeds limit");
        lines.push([text, Number(line.confidence)]);
    }
    return JSON.stringify({page: number, lines: lines});
}
