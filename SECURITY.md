# Security Policy

## Supported Versions

Only the latest version is supported. When in doubt visit mailu.io or setup.mailu.io. These pages always show the current version.
Master is the development branch. Security issues can be reported for this branch as well, but it is not advised to use master for production purposes and we may not issue security advisories affecting only the master branch.


| Version         | Supported          |
| -------         | ------------------ |
| master          | :white_check_mark: |
| current version | :white_check_mark: |
| < current version | :x:                |

## Scope of anti-spoofing protection

Mailu makes an exception for messages classified as mailing-list traffic because lists can redistribute mail on behalf of the original author. Senders can supply mailing-list headers themselves. The exception is intentional and is outside the scope of security reports. Delivery alone does not authenticate the address in the From header.

## Account enumeration and information disclosure

SMTP servers routinely reveal whether they accept mail for an address. Public signup and password recovery may also indicate whether an address is in use. We generally consider address availability alone out of scope.

Please report disclosures that go beyond address availability, such as private alias membership, forwarding destinations, hidden recipients or account data. Explain what an observer can learn beyond normal mail delivery and why it matters.

## Reporting a Vulnerability

[Report severe security issues privately](https://github.com/Mailu/Mailu/security/advisories/new). For minor issues that are safe to discuss publicly, open an issue in the Mailu/Mailu repository.

Maintainers read each advisory by hand. Please follow the [guidance for contributors](AGENTS.md) and keep reports focused. Include the affected version, relevant configuration, expected and observed behavior, and concrete impact. If you used AI, review the report yourself and distinguish what you verified from what you inferred.
