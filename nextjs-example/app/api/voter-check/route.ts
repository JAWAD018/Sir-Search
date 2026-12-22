import { NextRequest, NextResponse } from "next/server";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const noStore = { "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow" };

// PRIVATE LOCAL DEVELOPMENT ONLY. Do not expose this route in production
// until electoral-data permission and application-level access controls exist.
export async function POST(request: NextRequest) {
  if (process.env.NODE_ENV !== "development" ||
      process.env.ENABLE_LOCAL_OCR_TEST !== "true") {
    return NextResponse.json({ detail: "Private verification disabled." },
      { status: 403, headers: noStore });
  }
  const endpoint = process.env.OCR_API_URL;
  const key = process.env.OCR_SERVICE_KEY;
  if (!endpoint || !key) {
    return NextResponse.json({ detail: "OCR service not configured." },
      { status: 503, headers: noStore });
  }
  try {
    const { constituencyNumber, partNumber, epic } = await request.json();
    if (!Number.isInteger(constituencyNumber) || constituencyNumber < 57 || constituencyNumber > 71 ||
        !Number.isInteger(partNumber) || partNumber < 1 || partNumber > 9999 ||
        typeof epic !== "string" || !/^[A-Za-z]{3}\d{7}$/.test(epic)) {
      return NextResponse.json({ detail: "Invalid verification parameters." },
        { status: 422, headers: noStore });
    }
    const response = await fetch(`${endpoint.replace(/\/$/, "")}/verify`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-OCR-Key": key },
      body: JSON.stringify({ constituencyNumber, partNumber, epic: epic.toUpperCase() }),
      cache: "no-store",
      signal: AbortSignal.timeout(180_000),
    });
    const result = await response.json();
    return NextResponse.json(result, { status: response.status, headers: noStore });
  } catch {
    return NextResponse.json({ detail: "OCR verification unavailable. Try the official ECI PDF." },
      { status: 502, headers: noStore });
  }
}
