These public certificates are protocol trust material, not account credentials.

`oplus-service-ca-e1.pem` is the OPlus Service CA E1 certificate embedded in
the original Windows 17.100.15 `devicespace.exe` (SHA-256
`ffc6afcce147b9fe0e9aedb9566c10132a41b300347a2f30aa6ce7bda2fa3ef6`).
It anchors the certificate upgrade response independently of HTTPS.

`upgrade-20220831.json` is a public certificate response fixture with its trace
identifier removed. Its version is `1661914042667`; the leaf certificates are
valid from 2022-08-31 through 2027-08-31. Production fetches current certificates
and verifies their validity and signatures against the bundled issuer.
