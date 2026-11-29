// Local-only helper. Stdin is 16 key bytes followed by image bytes; stdout is
// AES-128-ECB/PKCS7 ciphertext. No credentials, arguments, files, or network I/O.
'use strict';
const fs = require('node:fs');
const { createCipheriv } = require('node:crypto');
try {
  const input = fs.readFileSync(0);
  if (input.length <= 16) process.exit(2);
  const cipher = createCipheriv('aes-128-ecb', input.subarray(0, 16), null);
  process.stdout.write(Buffer.concat([cipher.update(input.subarray(16)), cipher.final()]));
} catch {
  process.exit(1);
}
