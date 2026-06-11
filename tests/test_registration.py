"""
Pytest tests for the user registration validators and service.
"""

from __future__ import annotations

import sys
import os
from datetime import date, timedelta
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

# Ensure the repo root is on sys.path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from registration.validators import (
    DateOfBirthValidator,
    EmailValidator,
    PasswordValidator,
    PhoneValidator,
    UsernameValidator,
    ValidationResult,
)
from registration.models import User
from registration.service import RegistrationService


# ===========================================================================
# Helpers / fixtures
# ===========================================================================


def _make_db(
    user_by_email: Optional[User] = None,
    user_by_username: Optional[User] = None,
):
    """Build a mock db_session for RegistrationService tests."""
    db = MagicMock()
    db.get_user_by_email.return_value = user_by_email
    db.get_user_by_username.return_value = user_by_username
    db.get_verification_token.return_value = None

    def _create_user(user: User) -> User:
        return user

    db.create_user.side_effect = _create_user
    db.create_verification_token.return_value = None
    db.get_user_by_id.return_value = None
    return db


def _make_email_service():
    svc = MagicMock()
    svc.send_verification_email.return_value = None
    return svc


def _make_service(
    user_by_email: Optional[User] = None,
    user_by_username: Optional[User] = None,
):
    db = _make_db(user_by_email=user_by_email, user_by_username=user_by_username)
    email_svc = _make_email_service()
    return RegistrationService(db, email_svc, config={})


def _valid_registration_data(**overrides) -> dict:
    data = {
        "username": "johndoe99",
        "email": "john.doe@example.com",
        "password": "Tr0ub4dor&3",
        "confirm_password": "Tr0ub4dor&3",
        "date_of_birth": "1990-01-15",
        "agree_to_terms": True,
    }
    data.update(overrides)
    return data


# ===========================================================================
# EmailValidator tests
# ===========================================================================


class TestEmailValidator:
    def setup_method(self):
        self.v = EmailValidator()

    def test_valid_email_accepted(self):
        result = self.v.validate("user@example.com")
        assert result.valid is True
        assert result.errors == []

    def test_invalid_email_no_at(self):
        result = self.v.validate("userexample.com")
        assert result.valid is False
        assert any("'@'" in e or "@" in e for e in result.errors)

    def test_invalid_email_double_at(self):
        result = self.v.validate("user@@example.com")
        assert result.valid is False
        assert any("exactly one" in e or "one '@'" in e for e in result.errors)

    def test_valid_email_with_plus(self):
        result = self.v.validate("user+tag@example.com")
        assert result.valid is True

    def test_email_local_too_long(self):
        local = "a" * 65
        result = self.v.validate(f"{local}@example.com")
        assert result.valid is False
        assert any("64" in e for e in result.errors)

    def test_email_consecutive_dots_in_local(self):
        result = self.v.validate("user..name@example.com")
        assert result.valid is False

    def test_email_domain_no_dot(self):
        result = self.v.validate("user@examplecom")
        assert result.valid is False

    def test_email_total_too_long(self):
        # local (64) + @ (1) + label (63) + dot (1) + label (63) + .com (4) = 196? No.
        # Build something > 254: local=64, domain=63+dot+63+dot+63+".com" = 198 → total 263
        local = "a" * 64
        domain = "b" * 63 + "." + "c" * 63 + "." + "d" * 63 + ".com"
        email = f"{local}@{domain}"
        assert len(email) > 254
        result = self.v.validate(email)
        assert result.valid is False
        assert any("254" in e for e in result.errors)

    def test_disposable_domain_warning(self):
        result = self.v.validate("user@mailinator.com")
        assert any("disposable" in w.lower() for w in result.warnings)

    def test_normalize_lowercases_domain(self):
        normalised = self.v.normalize("User@EXAMPLE.COM")
        assert normalised == "User@example.com"

    def test_normalize_strips_whitespace(self):
        normalised = self.v.normalize("  user@example.com  ")
        assert normalised == "user@example.com"

    def test_is_disposable_domain_true(self):
        assert self.v.is_disposable_domain("mailinator.com") is True

    def test_is_disposable_domain_false(self):
        assert self.v.is_disposable_domain("gmail.com") is False


# ===========================================================================
# PhoneValidator tests
# ===========================================================================


class TestPhoneValidator:
    def setup_method(self):
        self.v = PhoneValidator()

    def test_valid_us_phone(self):
        result = self.v.validate("5551234567")
        assert result.valid is True

    def test_invalid_phone_too_short(self):
        result = self.v.validate("555123")
        assert result.valid is False
        assert result.errors

    def test_valid_us_phone_with_formatting(self):
        result = self.v.validate("(555) 123-4567")
        assert result.valid is True

    def test_us_phone_area_code_starts_with_0(self):
        result = self.v.validate("0551234567")
        assert result.valid is False

    def test_us_phone_area_code_starts_with_1(self):
        result = self.v.validate("1551234567")
        assert result.valid is False

    def test_valid_international_e164(self):
        result = self.v.validate("+447911123456", country_code="GB")
        assert result.valid is True

    def test_invalid_international_too_long(self):
        result = self.v.validate("+1234567890123456", country_code="INTL")
        assert result.valid is False

    def test_normalize_us_returns_digits_only(self):
        normalised = self.v.normalize("(555) 123-4567")
        assert normalised == "5551234567"

    def test_normalize_international_retains_plus(self):
        normalised = self.v.normalize("+447911123456")
        assert normalised == "+447911123456"

    def test_get_carrier_hint_known(self):
        hint = self.v.get_carrier_hint("5555551234")
        # prefix 555555 → "Test Carrier"
        assert hint == "Test Carrier"

    def test_get_carrier_hint_unknown(self):
        hint = self.v.get_carrier_hint("9995551234")
        assert hint is None


# ===========================================================================
# UsernameValidator tests
# ===========================================================================


class TestUsernameValidator:
    def setup_method(self):
        self.v = UsernameValidator()

    def test_valid_username_alphanumeric(self):
        result = self.v.validate("john_doe123")
        assert result.valid is True

    def test_username_too_short(self):
        result = self.v.validate("ab")
        assert result.valid is False
        assert any("3" in e for e in result.errors)

    def test_username_too_long(self):
        result = self.v.validate("a" * 31)
        assert result.valid is False

    def test_reserved_username(self):
        result = self.v.validate("admin")
        assert result.valid is False
        assert any("reserved" in e.lower() for e in result.errors)

    def test_reserved_username_case_insensitive(self):
        result = self.v.validate("ADMIN")
        assert result.valid is False

    def test_username_starts_with_underscore(self):
        result = self.v.validate("_badstart")
        assert result.valid is False

    def test_username_ends_with_hyphen(self):
        result = self.v.validate("badend-")
        assert result.valid is False

    def test_username_consecutive_underscores(self):
        result = self.v.validate("bad__name")
        assert result.valid is False

    def test_username_consecutive_hyphens(self):
        result = self.v.validate("bad--name")
        assert result.valid is False

    def test_username_invalid_chars(self):
        result = self.v.validate("user@name")
        assert result.valid is False

    def test_is_profane_detected(self):
        assert self.v.is_profane("fuckthis") is True

    def test_is_profane_clean(self):
        assert self.v.is_profane("cleanuser") is False


# ===========================================================================
# PasswordValidator tests
# ===========================================================================


class TestPasswordValidator:
    def setup_method(self):
        self.v = PasswordValidator()

    def test_strong_password(self):
        result = self.v.validate("Tr0ub4dor&3")
        assert result.valid is True

    def test_weak_password_no_special(self):
        result = self.v.validate("Password1")
        assert result.valid is False
        assert any("special" in e.lower() for e in result.errors)

    def test_password_too_short(self):
        result = self.v.validate("Ab1!")
        assert result.valid is False
        assert any("8" in e for e in result.errors)

    def test_password_too_long(self):
        result = self.v.validate("A" * 129 + "a1!")
        assert result.valid is False

    def test_password_no_uppercase(self):
        result = self.v.validate("password1!")
        assert result.valid is False
        assert any("uppercase" in e.lower() for e in result.errors)

    def test_password_no_lowercase(self):
        result = self.v.validate("PASSWORD1!")
        assert result.valid is False
        assert any("lowercase" in e.lower() for e in result.errors)

    def test_password_no_digit(self):
        result = self.v.validate("Password!!")
        assert result.valid is False
        assert any("digit" in e.lower() for e in result.errors)

    def test_common_password_rejected(self):
        result = self.v.validate("Password1!")
        assert result.valid is False
        assert any("common" in e.lower() for e in result.errors)

    def test_password_contains_username(self):
        result = self.v.validate("johndoe1234!", username="johndoe")
        assert result.valid is False
        assert any("username" in e.lower() for e in result.errors)

    def test_calculate_strength_score_high(self):
        score = self.v.calculate_strength_score("Tr0ub4dor&3XyZ!")
        assert score >= 60

    def test_calculate_strength_score_low(self):
        score = self.v.calculate_strength_score("aaaaaaaaa")
        assert score < 40


# ===========================================================================
# DateOfBirthValidator tests
# ===========================================================================


class TestDateOfBirthValidator:
    def setup_method(self):
        self.v = DateOfBirthValidator()

    def test_dob_valid_adult(self):
        result = self.v.validate("1990-01-15")
        assert result.valid is True

    def test_dob_too_young(self):
        ten_years_ago = date.today() - timedelta(days=365 * 10)
        dob_str = ten_years_ago.strftime("%Y-%m-%d")
        result = self.v.validate(dob_str)
        assert result.valid is False
        assert any("13" in e for e in result.errors)

    def test_dob_valid_slash_format(self):
        result = self.v.validate("01/15/1990")
        assert result.valid is True

    def test_dob_valid_dash_format(self):
        result = self.v.validate("15-01-1990")
        assert result.valid is True

    def test_dob_future_date(self):
        future = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
        result = self.v.validate(future)
        assert result.valid is False
        assert any("past" in e.lower() for e in result.errors)

    def test_dob_too_old(self):
        result = self.v.validate("1850-01-01")
        assert result.valid is False
        assert any("120" in e for e in result.errors)

    def test_dob_invalid_format(self):
        result = self.v.validate("January 1st 1990")
        assert result.valid is False

    def test_dob_valid_adult_slash_format(self):
        result = self.v.validate("03/25/1985")
        assert result.valid is True


# ===========================================================================
# RegistrationService tests
# ===========================================================================


class TestRegistrationService:
    def test_registration_service_success(self):
        """Valid data with mocked db + email service should return success."""
        service = _make_service()
        data = _valid_registration_data()
        success, result = service.register_user(data)
        assert success is True
        assert "id" in result
        assert result["username"] == "johndoe99"
        assert result["email"] == "john.doe@example.com"
        assert "password_hash" not in result

    def test_registration_service_duplicate_email(self):
        """Duplicate email should fail with a field error on 'email'."""
        existing_user = User.create_new(
            username="other_user",
            email="john.doe@example.com",
            password_hash="hashed",
        )
        service = _make_service(user_by_email=existing_user)
        data = _valid_registration_data()
        success, result = service.register_user(data)
        assert success is False
        assert "email" in result
        assert isinstance(result["email"], list)
        assert len(result["email"]) >= 1

    def test_registration_service_duplicate_username(self):
        """Duplicate username should fail with a field error on 'username'."""
        existing_user = User.create_new(
            username="johndoe99",
            email="other@example.com",
            password_hash="hashed",
        )
        service = _make_service(user_by_username=existing_user)
        data = _valid_registration_data()
        success, result = service.register_user(data)
        assert success is False
        assert "username" in result

    def test_registration_service_passwords_mismatch(self):
        """Mismatched passwords should fail."""
        service = _make_service()
        data = _valid_registration_data(confirm_password="DifferentPass1!")
        success, result = service.register_user(data)
        assert success is False
        assert "confirm_password" in result

    def test_registration_service_invalid_email(self):
        """Bad email should fail with field error."""
        service = _make_service()
        data = _valid_registration_data(email="not-an-email")
        success, result = service.register_user(data)
        assert success is False
        assert "email" in result

    def test_registration_service_weak_password(self):
        """Weak password should fail validation."""
        service = _make_service()
        data = _valid_registration_data(
            password="weakpass",
            confirm_password="weakpass",
        )
        success, result = service.register_user(data)
        assert success is False
        assert "password" in result

    def test_registration_service_terms_not_accepted(self):
        """Registration without accepting terms should fail."""
        service = _make_service()
        data = _valid_registration_data(agree_to_terms=False)
        success, result = service.register_user(data)
        assert success is False
        assert "agree_to_terms" in result

    def test_check_username_available_true(self):
        service = _make_service()
        assert service.check_username_available("newusername") is True

    def test_check_username_available_false(self):
        existing_user = User.create_new(
            username="taken",
            email="taken@example.com",
            password_hash="hashed",
        )
        service = _make_service(user_by_username=existing_user)
        assert service.check_username_available("taken") is False

    def test_check_email_available_true(self):
        service = _make_service()
        assert service.check_email_available("new@example.com") is True

    def test_check_email_available_false(self):
        existing_user = User.create_new(
            username="someone",
            email="taken@example.com",
            password_hash="hashed",
        )
        service = _make_service(user_by_email=existing_user)
        assert service.check_email_available("taken@example.com") is False

    def test_validate_registration_data_all_valid(self):
        service = _make_service()
        data = {
            "username": "validuser",
            "email": "valid@example.com",
            "password": "Str0ng!Pass",
            "phone": "5551234567",
            "date_of_birth": "1995-06-15",
        }
        is_valid, errors = service.validate_registration_data(data)
        assert is_valid is True
        assert errors == {}

    def test_validate_registration_data_multiple_errors(self):
        service = _make_service()
        data = {
            "username": "ab",           # too short
            "email": "notanemail",      # invalid
            "password": "weakpassword", # no uppercase, special, digit
        }
        is_valid, errors = service.validate_registration_data(data)
        assert is_valid is False
        assert "username" in errors
        assert "email" in errors
        assert "password" in errors

    def test_verify_email_token_not_found(self):
        service = _make_service()
        result = service.verify_email("nonexistent_token")
        assert result is False

    def test_resend_verification_user_not_found(self):
        service = _make_service()  # db returns None by default
        result = service.resend_verification("ghost@example.com")
        assert result is False

    def test_email_service_called_on_success(self):
        """Verify that email service is invoked upon successful registration."""
        db = _make_db()
        email_svc = _make_email_service()
        service = RegistrationService(db, email_svc, config={})

        data = _valid_registration_data()
        success, _ = service.register_user(data)
        assert success is True
        email_svc.send_verification_email.assert_called_once()

    def test_registration_service_optional_phone_validated(self):
        """An invalid phone number in registration data should fail."""
        service = _make_service()
        data = _valid_registration_data(phone="555")
        success, result = service.register_user(data)
        assert success is False
        assert "phone" in result
