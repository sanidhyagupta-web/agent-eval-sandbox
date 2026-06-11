"""
Registration validators for email, phone, username, password, and date of birth.
Provides ValidationResult dataclass and individual validator classes.
"""

from __future__ import annotations

import re
import string
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import List, Optional


@dataclass
class ValidationResult:
    """Result of a validation operation."""
    valid: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# EmailValidator
# ---------------------------------------------------------------------------

DISPOSABLE_DOMAINS = {
    "mailinator.com",
    "tempmail.com",
    "guerrillamail.com",
    "10minutemail.com",
    "throwam.com",
    "yopmail.com",
    "sharklasers.com",
    "guerrillamailblock.com",
    "grr.la",
    "guerrillamail.info",
    "trashmail.com",
    "trashmail.me",
    "trashmail.net",
    "dispostable.com",
    "mailnull.com",
    "spamgourmet.com",
    "spamgourmet.net",
    "spamgourmet.org",
    "maildrop.cc",
    "fakeinbox.com",
    "getairmail.com",
    "filzmail.com",
    "jetable.fr.nf",
    "spam4.me",
}

_EMAIL_LOCAL_RE = re.compile(r'^[a-zA-Z0-9._%+\-]+$')
_EMAIL_LABEL_RE = re.compile(r'^[a-zA-Z0-9]([a-zA-Z0-9\-]*[a-zA-Z0-9])?$')


class EmailValidator:
    """Validates and normalises email addresses."""

    def validate(self, email: str) -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []

        if not isinstance(email, str):
            return ValidationResult(valid=False, errors=["Email must be a string."])

        email = email.strip()

        # Total length
        if len(email) > 254:
            errors.append("Email address must not exceed 254 characters.")

        # Must contain exactly one @
        at_count = email.count("@")
        if at_count == 0:
            errors.append("Email address must contain an '@' symbol.")
            return ValidationResult(valid=False, errors=errors, warnings=warnings)
        if at_count > 1:
            errors.append("Email address must contain exactly one '@' symbol.")
            return ValidationResult(valid=False, errors=errors, warnings=warnings)

        local, domain = email.rsplit("@", 1)

        # Local part checks
        if len(local) == 0:
            errors.append("Local part (before '@') must not be empty.")
        elif len(local) > 64:
            errors.append("Local part (before '@') must not exceed 64 characters.")

        if local and not _EMAIL_LOCAL_RE.match(local):
            errors.append(
                "Local part contains invalid characters. "
                "Allowed: letters, digits, and ._%+-"
            )

        if ".." in local:
            errors.append("Local part must not contain consecutive dots.")

        if local.startswith(".") or local.endswith("."):
            errors.append("Local part must not start or end with a dot.")

        # Domain checks
        if not domain:
            errors.append("Domain (after '@') must not be empty.")
        else:
            if "." not in domain:
                errors.append("Domain must contain at least one dot.")
            else:
                labels = domain.split(".")
                for label in labels:
                    if len(label) == 0:
                        errors.append("Domain must not contain consecutive dots or leading/trailing dots.")
                        break
                    if len(label) > 63:
                        errors.append(f"Domain label '{label}' must not exceed 63 characters.")
                    if not _EMAIL_LABEL_RE.match(label):
                        errors.append(
                            f"Domain label '{label}' contains invalid characters or format."
                        )

            # Disposable domain warning
            if self.is_disposable_domain(domain.lower()):
                warnings.append(
                    f"Domain '{domain}' is a known disposable email provider."
                )

        return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)

    def is_disposable_domain(self, domain: str) -> bool:
        """Return True if the domain is a known disposable email provider."""
        return domain.lower() in DISPOSABLE_DOMAINS

    def normalize(self, email: str) -> str:
        """Lowercase the domain portion and strip surrounding whitespace."""
        email = email.strip()
        if "@" not in email:
            return email.lower()
        local, domain = email.rsplit("@", 1)
        return f"{local}@{domain.lower()}"


# ---------------------------------------------------------------------------
# PhoneValidator
# ---------------------------------------------------------------------------

# Mapping of first-6-digit prefixes to carrier names (US examples)
_CARRIER_HINTS: dict = {
    "555555": "Test Carrier",
    "212200": "Verizon Wireless",
    "212555": "AT&T Mobility",
    "310000": "T-Mobile USA",
    "310010": "T-Mobile USA",
    "310026": "T-Mobile USA",
    "310030": "T-Mobile USA",
    "311480": "Verizon Wireless",
    "311490": "Verizon Wireless",
    "312530": "Sprint",
    "316010": "Sprint",
    "320003": "US Cellular",
    "370000": "Boost Mobile",
    "404200": "AT&T Mobility",
    "470000": "Google Fi",
}


class PhoneValidator:
    """Validates and normalises phone numbers."""

    def validate(self, phone: str, country_code: str = "US") -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []

        if not isinstance(phone, str):
            return ValidationResult(valid=False, errors=["Phone must be a string."])

        phone = phone.strip()

        if country_code.upper() == "US":
            digits = re.sub(r'\D', '', phone)
            # Accept 11-digit with leading 1
            if len(digits) == 11 and digits[0] == "1":
                digits = digits[1:]
            if len(digits) != 10:
                errors.append(
                    f"US phone number must be exactly 10 digits (got {len(digits)})."
                )
            else:
                if digits[0] == "0":
                    errors.append("US phone number area code cannot start with 0.")
                if digits[0] == "1":
                    errors.append("US phone number area code cannot start with 1.")
        else:
            # International: E.164 format
            if phone.startswith("+"):
                digits = re.sub(r'\D', '', phone[1:])
                total = len(digits)
                if total < 7 or total > 15:
                    errors.append(
                        f"International phone number must have 7-15 digits (got {total})."
                    )
            else:
                # Treat as generic international without + prefix
                digits = re.sub(r'\D', '', phone)
                if len(digits) < 7 or len(digits) > 15:
                    errors.append(
                        "International phone number must have 7-15 digits."
                    )
                else:
                    warnings.append(
                        "International phone number provided without '+' prefix; "
                        "consider using E.164 format."
                    )

        return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)

    def normalize(self, phone: str) -> str:
        """Return digits-only string for US; +{digits} for international."""
        phone = phone.strip()
        if phone.startswith("+"):
            digits = re.sub(r'\D', '', phone[1:])
            return f"+{digits}"
        digits = re.sub(r'\D', '', phone)
        # Strip leading country code 1 for US if 11 digits
        if len(digits) == 11 and digits[0] == "1":
            digits = digits[1:]
        return digits

    def get_carrier_hint(self, phone: str) -> Optional[str]:
        """Return carrier name based on first 6 digits, or None if unknown."""
        digits = self.normalize(phone)
        if digits.startswith("+"):
            digits = digits[1:]
        prefix = digits[:6]
        return _CARRIER_HINTS.get(prefix)


# ---------------------------------------------------------------------------
# UsernameValidator
# ---------------------------------------------------------------------------

RESERVED_USERNAMES = {
    "admin", "administrator", "root", "system", "api", "www", "mail",
    "ftp", "smtp", "pop", "imap", "webmaster", "postmaster", "hostmaster",
    "abuse", "noc", "security", "support", "help", "info", "contact",
    "sales", "billing", "marketing", "legal", "privacy", "terms",
    "login", "logout", "register", "signup", "signin", "signout",
    "dashboard", "profile", "settings", "account", "user", "users",
    "mod", "moderator", "staff", "team", "official",
}

_USERNAME_RE = re.compile(r'^[a-zA-Z0-9_\-]+$')

PROFANE_TERMS = {
    "fuck", "shit", "asshole", "bastard", "bitch", "cunt",
    "dick", "prick", "pussy", "whore", "nigger", "faggot",
}


class UsernameValidator:
    """Validates usernames for registration."""

    def validate(self, username: str) -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []

        if not isinstance(username, str):
            return ValidationResult(valid=False, errors=["Username must be a string."])

        if len(username) < 3:
            errors.append("Username must be at least 3 characters long.")

        if len(username) > 30:
            errors.append("Username must not exceed 30 characters.")

        if username and not _USERNAME_RE.match(username):
            errors.append(
                "Username may only contain letters, digits, underscores, and hyphens."
            )

        if username and (username[0] in "_-" or username[-1] in "_-"):
            errors.append("Username must not start or end with an underscore or hyphen.")

        if re.search(r'[_\-]{2,}', username):
            errors.append("Username must not contain consecutive underscores or hyphens.")

        lower = username.lower()
        if lower in RESERVED_USERNAMES:
            errors.append(
                f"'{username}' is a reserved name and cannot be used as a username."
            )

        if self.is_profane(username):
            errors.append("Username contains prohibited language.")

        return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)

    def is_profane(self, username: str) -> bool:
        """Return True if the username contains any blocked terms."""
        lower = username.lower()
        for term in PROFANE_TERMS:
            if term in lower:
                return True
        return False


# ---------------------------------------------------------------------------
# PasswordValidator
# ---------------------------------------------------------------------------

COMMON_PASSWORDS = {
    "Password1!", "Password1@", "Password123!", "Qwerty123!",
    "Welcome1!", "Admin1234!", "Letmein1!", "Football1!",
    "Monkey123!", "Dragon123!", "Master123!", "Shadow123!",
    "Summer2023!", "Winter2023!", "Spring2023!", "Autumn2023!",
    "Iloveyou1!", "Superman1!", "Batman123!", "Trustno1!",
    "P@ssword1", "P@ssw0rd1", "P455w0rd!", "Passw0rd!",
}

_SPECIAL_CHARS = set(string.punctuation)


class PasswordValidator:
    """Validates password strength."""

    def validate(self, password: str, username: Optional[str] = None) -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []

        if not isinstance(password, str):
            return ValidationResult(valid=False, errors=["Password must be a string."])

        if len(password) < 8:
            errors.append("Password must be at least 8 characters long.")

        if len(password) > 128:
            errors.append("Password must not exceed 128 characters.")

        if not any(c.isupper() for c in password):
            errors.append("Password must contain at least one uppercase letter.")

        if not any(c.islower() for c in password):
            errors.append("Password must contain at least one lowercase letter.")

        if not any(c.isdigit() for c in password):
            errors.append("Password must contain at least one digit.")

        if not any(c in _SPECIAL_CHARS for c in password):
            errors.append("Password must contain at least one special character.")

        # Check common password list (case-insensitive)
        if password in COMMON_PASSWORDS or password.lower() in {p.lower() for p in COMMON_PASSWORDS}:
            errors.append("Password is too common. Please choose a more unique password.")

        # Check that password does not contain the username
        if username and username.lower() in password.lower():
            errors.append("Password must not contain your username.")

        score = self.calculate_strength_score(password)
        if score < 30:
            warnings.append(f"Password strength is low (score: {score}/100).")
        elif score < 60:
            warnings.append(f"Password strength is moderate (score: {score}/100).")

        return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)

    def calculate_strength_score(self, password: str) -> int:
        """
        Return a strength score from 0 to 100.

        Scoring breakdown:
          - Length bonus (up to 30 pts)
          - Character variety (up to 40 pts)
          - Pattern penalties (up to -30 pts)
        """
        score = 0

        # Length bonus
        length = len(password)
        if length >= 8:
            score += 10
        if length >= 12:
            score += 10
        if length >= 16:
            score += 10

        # Character variety
        has_upper = any(c.isupper() for c in password)
        has_lower = any(c.islower() for c in password)
        has_digit = any(c.isdigit() for c in password)
        has_special = any(c in _SPECIAL_CHARS for c in password)

        variety_count = sum([has_upper, has_lower, has_digit, has_special])
        score += variety_count * 10  # up to 40 pts

        # Unique character ratio bonus
        unique_ratio = len(set(password)) / max(len(password), 1)
        score += int(unique_ratio * 20)  # up to 20 pts

        # Pattern penalties
        if re.search(r'(.)\1{2,}', password):
            score -= 10  # repeated chars

        if re.search(r'(012|123|234|345|456|567|678|789|890|abc|bcd|cde|def)', password.lower()):
            score -= 10  # sequential patterns

        if password.lower() in {p.lower() for p in COMMON_PASSWORDS}:
            score -= 30

        return max(0, min(100, score))


# ---------------------------------------------------------------------------
# DateOfBirthValidator
# ---------------------------------------------------------------------------

_DOB_FORMATS = [
    ("%Y-%m-%d", re.compile(r'^\d{4}-\d{2}-\d{2}$')),
    ("%m/%d/%Y", re.compile(r'^\d{2}/\d{2}/\d{4}$')),
    ("%d-%m-%Y", re.compile(r'^\d{2}-\d{2}-\d{4}$')),
]

_MIN_AGE = 13
_MAX_AGE = 120


class DateOfBirthValidator:
    """Validates date-of-birth strings in multiple formats."""

    def validate(self, dob: str) -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []

        if not isinstance(dob, str):
            return ValidationResult(valid=False, errors=["Date of birth must be a string."])

        dob = dob.strip()
        parsed: Optional[date] = None

        for fmt, pattern in _DOB_FORMATS:
            if pattern.match(dob):
                try:
                    parsed = datetime.strptime(dob, fmt).date()
                    break
                except ValueError:
                    errors.append(
                        f"Date '{dob}' matched format '{fmt}' but contains an invalid date."
                    )
                    return ValidationResult(valid=False, errors=errors, warnings=warnings)

        if parsed is None:
            errors.append(
                "Date of birth must be in one of the formats: "
                "YYYY-MM-DD, MM/DD/YYYY, or DD-MM-YYYY."
            )
            return ValidationResult(valid=False, errors=errors, warnings=warnings)

        today = date.today()

        if parsed >= today:
            errors.append("Date of birth must be in the past.")

        # Calculate age
        age = today.year - parsed.year - (
            (today.month, today.day) < (parsed.month, parsed.day)
        )

        if age < _MIN_AGE:
            errors.append(
                f"You must be at least {_MIN_AGE} years old to register "
                f"(calculated age: {age})."
            )

        if age > _MAX_AGE:
            errors.append(
                f"Date of birth indicates an age of {age}, which exceeds the "
                f"maximum allowed age of {_MAX_AGE}."
            )

        return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)
