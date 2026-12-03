# QRBank mobile camera scanning

Scan Mode offers an optional camera input alongside the existing USB scanner and
manual entry. It requires a secure context (HTTPS, or localhost while developing),
a browser that grants camera access, and access to the QRBank site. The camera is **never** started automatically.

## Flow and safeguards

1. Open a classroom, make it active, and enter Scan Mode.
2. Choose **Start camera scanning** and grant camera permission.
3. Scan a student QR (`STUDENT:01`), then an action or Quick Action.
4. If transaction confirmation is enabled, confirm or cancel before continuing.
5. Move a QR out of the frame before scanning that same code again, or choose
   **Stop camera** to release the camera immediately.

Camera results populate and submit the **same** `scan-form` as USB scans. No
alternate transaction endpoint is introduced. CSRF, classroom authorization,
student-selection timeouts, action validity, idempotency, and financial posting
remain entirely server-enforced. The page never sends images/video to QRBank.

The camera panel is placed outside `<main>` so the existing partial-page update
does not destroy the live video when showing a student selection or transaction
result. Scanning is ignored while a request is in progress or while an action
awaits confirmation. The reader is stopped when the user chooses Stop, hides the
tab, or leaves the page.

## QR decoder dependency

The exact published `@zxing/browser` 0.2.1 UMD decoder is shipped with QRBank
and loaded on demand from the QRBank origin. The pinned SHA-384 integrity
check is unchanged. Camera activation makes no CDN request and sends no
camera imagery to a third party. A device still needs access to QRBank itself.

The vendored gzip file is copied verbatim from the npm package. Its decompressed
JavaScript matches the existing approved integrity hash. Upstream MIT and
Apache-2.0 license notices are shipped in `app/assets/` for the browser wrapper
and bundled dependencies (`@zxing/library` and `ts-custom-error`). For an
upgrade, verify the published bundle and its dependencies, preserve notices,
and update the versioned URL and integrity hash together.

## Manual device checks before deployment

- On Android Chrome and iOS Safari, grant permission, scan a student and action,
  and verify the expected result and balance.
- With confirmation enabled, verify no second QR posts until confirmation.
- Keep the same QR visible for several seconds: it must not repeatedly submit.
  Remove the QR and reintroduce it to scan the same code again.
- Try an unrelated QR, a revoked/invalid code, and an expired selection.
- Check Stop, tab hide, navigation away, camera denied, insecure HTTP, and an
  unavailable decoder endpoint. USB scanning must remain available in every case.

CI can validate the generated controls and server route behavior but does not
simulate hardware cameras; device/browser acceptance remains a release check.
