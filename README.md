# TakeGeeks private SIR OCR service

This is a **protected staging/testing service**, not a public voter database. It wraps your supplied optimized EPIC-only Python engine, preserves its CLI and parallel search, validates the PDF's selected constituency/part, and returns only a masked EPIC, possible deletion marker and official page references. It does not export an individual roster or persist voter data. Do not enable it for public use until you have permission for the intended use and appropriate application-level access controls. ECI's official voter search remains authoritative.

## 1. Local Windows test (without Docker)

Open PowerShell in this folder:

```powershell
python -m pip install -r requirements.txt
$env:ENABLE_PRIVATE_OCR = "true"
$env:OCR_SERVICE_KEY = python -c "import secrets; print(secrets.token_hex(32))"
$env:OCR_WORKERS = "2"
python -m uvicorn main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Tesseract is required locally. If it is installed but not on PATH, set `$env:TESSERACT_CMD = "C:\Program Files\Tesseract-OCR\tesseract.exe"`.

In another PowerShell terminal, call `http://127.0.0.1:8000/health`. For private tests, copy the same secret into that shell and use the steps in section 3. Do not commit the secret.

## 2. Render Docker deployment

1. Extract this folder and push its contents into a private GitHub repository.
2. Create a Render **Web Service**, connect the repository, and select **Docker** as its runtime.
3. Use the root Dockerfile. No custom build or start command is required.
4. Select a testing instance. For a small/free instance set `OCR_WORKERS=1`; one job is processed at a time.
5. Add these environment variables through the Render dashboard:
   - `OCR_SERVICE_KEY`: a long random secret (minimum 32 characters), kept server-side.
   - `ENABLE_PRIVATE_OCR`: leave `false` except for authorized private testing.
   - `OCR_WORKERS`: 1 initially.
   - `REQUESTS_PER_MINUTE`: 6 initially.
6. Set the health check path to `/health`.
7. Deploy. Open your service's `https://YOUR-SERVICE.onrender.com/health` URL. A healthy Docker image should report `ocrAvailable: true`.

Render free services can sleep and may be slow for OCR. The exact benchmark from a desktop will not carry over to the free instance; measure first. Docker includes Tesseract and English language data.

## 3. Protected endpoint test

In PowerShell, enter your service and the secret privately. Check only your own record.

```powershell
$base = "https://YOUR-SERVICE.onrender.com"
$secret = Read-Host "OCR service secret"
$epic = Read-Host "Your own EPIC"
$payload = @{
  constituencyNumber = 59
  partNumber = 194
  epic = $epic
} | ConvertTo-Json

Invoke-RestMethod -Uri "$base/verify" -Method Post -Headers @{
    "X-OCR-Key" = $secret
} -ContentType "application/json" -Body $payload

Remove-Variable secret,epic,payload
```

The request retrieves one selected official PDF only. If the official server rejects cloud-hosted access, use the official website; do not bypass CAPTCHA, blocks, or access controls. The API returns 429 when rate limited or busy. The response is no-store and should not be put into analytics or a database.

## 4. Connect existing TakeGeeks Next.js (private local dev)

Copy `nextjs-example/app/api/voter-check/route.ts` into your corresponding App Router directory (use `src/app` if your site uses that structure).

In TakeGeeks' uncommitted `.env.local`:

```env
ENABLE_LOCAL_OCR_TEST=true
OCR_API_URL=https://YOUR-SERVICE.onrender.com
OCR_SERVICE_KEY=your-same-server-secret
```

Run `npm run dev`. Call the local Next.js route from a private development form:

```ts
const response = await fetch("/api/voter-check", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ constituencyNumber, partNumber, epic }),
});
const data = await response.json();
```

The provided Next.js proxy is deliberately **disabled in production**. Do not place the secret in a `NEXT_PUBLIC_` environment variable, or call the Render service directly from a browser. Do not enable any production public verification without suitable permission and access controls.

## 5. Result interpretation

- `matching_card_found_review_required`: OCR matched one or more cards; check the referenced original pages.
- `candidate_deletion_marker`: a possible marking was recognized; confirm the official original.
- `no_ocr_match`: OCR found nothing in the selected PDF; this does **not** mean the voter was deleted.
- `401/403/503`: configuration or private access required.
- `422/502`: selected PDF could not be validated or processed.

The supplied engine was calibrated on the English Telangana SIR Final Roll 2026 sample. Coverage of all part layouts, names or EPIC formats remains unverified. This package does not bypass access controls, bulk download voter rolls, create a personal data database, or provide public name search.

Official documentation:
- https://render.com/docs/docker
- https://render.com/docs/free
- https://electoralsearch.eci.gov.in/

## 6. Run offline API smoke tests

Install the development requirements and run:

```powershell
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
```

The packaged tests use synthetic data and mock the PDF/OCR operations. The author also ran the API through the actual OCR engine using the supplied sample PDF, with download mocked locally; no source voter PDFs or personal records are included in this package. Docker build and a live Render deployment have not been verified.
