Encryption protocol
===================
GlobaLeaks implements an encryption protocol specifically designed for anonymous whistleblowing applications.

Post-quantum protection is achieved implementing hybrid key encapsulation using ML-KEM-1024 and ECDH on P-384, as specified by the Composite ML-KEM of the IETF LAMPS working group.

The protocol has been developed and validated in collaboration with the `Open Technology Fund <https://www.opentech.fund/results/supported-projects/globaleaks/>`_ and represents a trade-off between security and usability. It is designed to be user-friendly for whistleblowers while providing reasonable protection against attackers attempting to breach the backend and perform brute-force decryption.

Encryption is applied to each submission, protecting answers to questionnaires, comments, attachments, and associated metadata. The encryption keys are assigned per user and per report, ensuring that only whistleblowers and their intended recipients can access the reports. This means that if users forget their passwords, they will lose access to the data in their accounts.

To enable users to recover their accounts in case they forget their passwords, the system includes a `Key Recovery`_ mechanism and provides each user with an Account Recovery Key. This measure ensures that users with their own Account Recovery Key can always restore access to their account and the data it contains.

To prevent data loss in case users lose both their password and their account recovery key, the system can be configured to use a `Key Escrow`_ mechanism. This delegates the responsibility of supporting users in recovering access to their accounts to administrators. This capability enhances the project's resilience against data loss due to users' death or conflicts of interest within the recipient team. However, it also means that administrators with access to escrow keys could potentially access other users' accounts and data. Project owners should carefully decide whether to enable this feature based on the project's threat model and document their decision in the project's privacy policies.

Encryption's workflow
#####################
* Users choose a secure personal password during their first login using an account activation link.
* The system creates a personal asymmetric keypair for each user and stores the private key symmetrically encrypted with a secret derived from the user's password.
* Each user's private key is protected by the Key Recovery mechanism and, if enabled, by the Key Escrow mechanism.
* The whistleblower files a report.
* The system assigns a unique 16-digit receipt number to the whistleblower.
* The system generates an asymmetric keypair for the whistleblower and stores the private key symmetrically encrypted with a secret derived from the whistleblower’s receipt number.
* The system generates an asymmetric keypair for encrypting the report, attachments, comments, and associated metadata, and stores a copy of the private key encrypted for each involved user using their own public key.
* The system encrypts the report, comments, and metadata with a random content key generated and stored together with the private key generated for the report, and each attachment with a random key encrypted with the public key generated for the report.
* The system grants each involved user access to their reports and facilitates communication by automatically locking and unlocking the involved keys when a report is accessed or new communication is made.

Encryption's details
####################
Algorithms
----------
.. csv-table::
   :header: "Type", "Implementation"

   "Asymmetric encryption", "Hybrid key encapsulation id-MLKEM1024-ECDH-P384-SHA3-256 of the Composite ML-KEM of the IETF LAMPS working group (`draft-ietf-lamps-pq-composite-kem <https://datatracker.ietf.org/doc/draft-ietf-lamps-pq-composite-kem/>`_), combining ML-KEM-1024 (FIPS 203) and ECDH on P-384: the shared secret is SHA3-256(mlkemSS || tradSS || tradCT || tradPK || Label), so that the combination is secure if either component is. The implementation is verified with the test vectors of the specification. The payload is encrypted with AES-256-GCM, authenticating the ciphertexts of the key encapsulation as associated data."
   "Symmetric encryption", "AES-256-GCM."
   "Reports content", "AES-256-GCM with a random content key generated with the report key and wrapped together with it for each holder of the report (multi-recipient envelope encryption), so that a report is decrypted with a single key decapsulation. With a hybrid report key no other format is accepted for the content of a report, as this one can be produced only by who holds the content key."
   "Files encryption", "AES-256-GCM in the STREAM construction, with a random key per file encrypted with the public key of the report; reordered, duplicated, removed or truncated chunks are rejected. Random padding (about 5%) is applied to obscure the exact file size."

Data encrypted by previous versions with `Libsodium <https://doc.libsodium.org/>`_ (SealedBoxes, SecretBoxes and SecretStream) remains readable. The keys of the users and the escrow keys are upgraded to the hybrid key encapsulation at the login of their holders: as required by the specification the hybrid key is freshly generated, and the previous X25519 key is kept with it only to decrypt the existing data; the reports of a tenant use the hybrid encryption once all the users of the tenant having a key, the disabled ones included, have a hybrid key, and the previous one until then: from that moment on no X25519 key is generated anymore for its users, so that the key of a hybrid report is never encrypted with X25519 alone, neither for its recipients nor for the recipients and the custodians that are given access to it later. The key and the content of a report created before are upgraded, with a new key and a new content key, at the following login of any of its whistleblower, recipients and custodians, once also its whistleblower has a hybrid key, so that the content written afterwards is not readable with the previous key; the attachments already stored are not rewritten: the key of each file encrypted with the key of the report is re-encrypted with the hybrid key encapsulation and appended to the file, and the one encrypted with X25519 alone is removed from its header; the files of the reports of the earlier storage models, encrypted with a key of their own, keep it.

Users’ credentials
------------------
The system uses two types of credentials depending on the user role:

.. csv-table::
   :header: "Credentials type", "User role"

   "Passwords", "Used for authenticating users identified by a username"
   "Receipts", "16-digit random secrets used for authenticating anonymous whistleblowers"

Assumptions:

* The system enforces strong password complexity.
* The system enforces expiration of receipts according to a strict data retention policy that limits the number of concurrent active receipts.

Users’ keys
-----------
.. csv-table::
   :header: "Type", "Generation", "Storage"

   "Hybrid ML-KEM-1024 + P-384 keypair, stored in the standard formats of the specification (`§4 <https://datatracker.ietf.org/doc/html/draft-ietf-lamps-pq-composite-kem-24#section-4>`__ and `§5.1 <https://datatracker.ietf.org/doc/html/draft-ietf-lamps-pq-composite-kem-24#section-5.1>`__): the public key as a SubjectPublicKeyInfo (`RFC 5280 <https://www.rfc-editor.org/rfc/rfc5280>`__) and the private key (the 64 bytes seed of ML-KEM of `FIPS 203 <https://csrc.nist.gov/pubs/fips/203/final>`__ and the ECPrivateKey of P-384 of `RFC 5915 <https://www.rfc-editor.org/rfc/rfc5915>`__) as a PKCS#8 OneAsymmetricKey (`RFC 5958 <https://www.rfc-editor.org/rfc/rfc5958>`__), both base64 encoded as in the `test vectors <https://datatracker.ietf.org/doc/html/draft-ietf-lamps-pq-composite-kem-24#appendix-G>`__ of the specification. The keys upgraded from a previous version also carry the previous X25519 key as a PKCS#8 OneAsymmetricKey (`RFC 8410 <https://www.rfc-editor.org/rfc/rfc8410>`__)", "Generated by the backend during first user login for authenticated users and upon submission for whistleblowers", "Keys are stored on the backend encrypted using symmetric encryption. The symmetric key used for encrypting users’ keys is derived from the users’ credentials using the KDF function `Argon2ID <https://password-hashing.net/argon2-specs.pdf>`_. The parameters for Argon2ID used for KDF are stronger than those used for user authentication, with the hash stored. The parameters are selected to require 128MB of memory per login and 1 second of computation."

Data encryption's keys
----------------------
.. csv-table::
   :header: "Type", "Generation", "Storage"

   "256-bit keys", "Generated by the backend for each file", "Each key is stored in its file on the backend filesystem, encrypted using asymmetric encryption."

Key generation
##############
Users' encryption keys are automatically generated during the first login and secured using the user passphrase. This straightforward but effective key generation policy requires users to complete their first login before being able to receive reports.

Key recovery
############
The system implements a key recovery mechanism using a recovery key and symmetric encryption.

When a user key is generated, the private key is symmetrically encrypted with a randomly generated recovery key.

For usability reasons, this recovery key is also securely encrypted and stored on the backend, allowing logged-in users who possess their password to retrieve and print their own account recovery key.

Key escrow
##########
The system offers an optional key escrow mechanism to mitigate data loss in the event of users losing their passwords.

Key escrow can be enabled during the initial application setup or in the advanced settings of the software.

We recommend enabling this option to protect whistleblowers' submissions in cases where recipients lose their passwords. However, if you want to set up a system where only recipients can access submissions, we advise against using this feature.

When enabled, the system generates and assigns an escrow key to the administrator who activated the feature. This key is then used to encrypt every system key, with a copy preserved that any administrator with the escrow key can unlock.

Administrators with access to the escrow key can assist internal users with password recovery and issue password resets. They can also grant this privilege to other administrators or disable the feature entirely.
