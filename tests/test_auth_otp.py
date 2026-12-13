import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from app import create_app
from app.extensions import db
from app.models import User
from app.utils.telegram_otp import (
    OTP_EXPIRY_SECONDS,
    generate_otp_code,
    send_otp_to_user,
)


class TestLoginOtp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(cls.temp_dir.name, "otp_test.db")
        cls.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
                "SECRET_KEY": "test-otp-secret",
            }
        )

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cls.temp_dir.cleanup()

    def setUp(self):
        self.client = self.app.test_client()
        with self.app.app_context():
            db.drop_all()
            db.create_all()
            user = User(
                name="OTP Test User",
                email="otp@example.com",
                role="admin",
                status="aktif",
                telegram_chat_id="123456",
                telegram_username="otp_test",
            )
            user.set_password("correct-password")
            db.session.add(user)
            db.session.commit()
            self.user_id = user.user_id

    @staticmethod
    def issue_test_otp(user):
        user.otp_code = "123456"
        user.otp_expires_at = datetime.utcnow() + timedelta(
            seconds=OTP_EXPIRY_SECONDS
        )
        return True, user.otp_code

    def login_request(self):
        return self.client.post(
            "/auth/login-api",
            json={"email": "otp@example.com", "password": "correct-password"},
        )

    def assert_not_logged_in(self):
        with self.client.session_transaction() as browser_session:
            self.assertNotIn("_user_id", browser_session)

    def test_password_alone_does_not_log_user_in(self):
        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=True,
        ), patch(
            "app.modules.auth.routes.send_otp_to_user",
            side_effect=self.issue_test_otp,
        ):
            response = self.login_request()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["requires_otp"])
        self.assert_not_logged_in()

    def test_login_fails_closed_when_telegram_is_not_configured(self):
        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=False,
        ), patch("app.modules.auth.routes.send_otp_to_user") as send_otp:
            response = self.login_request()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["success"])
        send_otp.assert_not_called()
        self.assert_not_logged_in()

    def test_login_fails_closed_when_user_has_no_telegram_chat_id(self):
        with self.app.app_context():
            User.query.get(self.user_id).telegram_chat_id = None
            db.session.commit()

        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=True,
        ), patch("app.modules.auth.routes.send_otp_to_user") as send_otp:
            response = self.login_request()

        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.get_json()["telegram_setup_required"])
        send_otp.assert_not_called()
        self.assert_not_logged_in()

    def test_otp_verification_requires_a_password_verified_session(self):
        with self.app.app_context():
            user = User.query.get(self.user_id)
            user.otp_code = "123456"
            user.otp_expires_at = datetime.utcnow() + timedelta(seconds=60)
            db.session.commit()

        response = self.client.post(
            "/auth/verify-otp-api",
            json={"email": "otp@example.com", "otp": "123456"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.get_json()["restart_login"])
        self.assert_not_logged_in()

    def test_valid_otp_completes_login_and_is_consumed(self):
        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=True,
        ), patch(
            "app.modules.auth.routes.send_otp_to_user",
            side_effect=self.issue_test_otp,
        ):
            login_response = self.login_request()

        self.assertEqual(login_response.status_code, 200)
        verify_response = self.client.post(
            "/auth/verify-otp-api",
            json={"email": "otp@example.com", "otp": "123456"},
        )

        self.assertEqual(verify_response.status_code, 200)
        self.assertTrue(verify_response.get_json()["success"])
        self.assertEqual(self.client.get("/api/me").status_code, 200)
        with self.app.app_context():
            user = User.query.get(self.user_id)
            self.assertIsNone(user.otp_code)
            self.assertIsNone(user.otp_expires_at)

    def test_resend_is_server_rate_limited(self):
        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=True,
        ), patch(
            "app.modules.auth.routes.send_otp_to_user",
            side_effect=self.issue_test_otp,
        ) as send_otp:
            self.login_request()
            response = self.client.post(
                "/auth/resend-otp-api",
                json={"email": "otp@example.com"},
            )

        self.assertEqual(response.status_code, 429)
        self.assertGreater(response.get_json()["retry_after"], 0)
        self.assertEqual(send_otp.call_count, 1)

    def test_repeated_password_login_reuses_active_otp(self):
        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=True,
        ), patch(
            "app.modules.auth.routes.send_otp_to_user",
            side_effect=self.issue_test_otp,
        ) as send_otp:
            first_response = self.login_request()
            second_response = self.login_request()

        self.assertTrue(first_response.get_json()["requires_otp"])
        self.assertTrue(second_response.get_json()["requires_otp"])
        self.assertEqual(send_otp.call_count, 1)
        verify_response = self.client.post(
            "/auth/verify-otp-api",
            json={"email": "otp@example.com", "otp": "123456"},
        )
        self.assertEqual(verify_response.status_code, 200)

    def test_resend_does_not_reset_failed_attempts(self):
        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=True,
        ), patch(
            "app.modules.auth.routes.send_otp_to_user",
            side_effect=self.issue_test_otp,
        ):
            self.login_request()

        with self.app.app_context():
            user = User.query.get(self.user_id)
            user.otp_failed_attempts = 2
            user.otp_expires_at = datetime.utcnow() + timedelta(seconds=30)
            db.session.commit()

        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=True,
        ), patch(
            "app.modules.auth.routes.send_otp_to_user",
            side_effect=self.issue_test_otp,
        ):
            response = self.client.post(
                "/auth/resend-otp-api",
                json={"email": "otp@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            self.assertEqual(
                User.query.get(self.user_id).otp_failed_attempts,
                2,
            )

    def test_three_wrong_codes_lock_otp_verification(self):
        with patch(
            "app.modules.auth.routes.is_telegram_configured",
            return_value=True,
        ), patch(
            "app.modules.auth.routes.send_otp_to_user",
            side_effect=self.issue_test_otp,
        ), patch("app.modules.auth.routes.send_telegram_message"):
            self.login_request()
            responses = [
                self.client.post(
                    "/auth/verify-otp-api",
                    json={"email": "otp@example.com", "otp": "999999"},
                )
                for _ in range(3)
            ]

        self.assertEqual(
            [response.status_code for response in responses],
            [400, 400, 429],
        )
        self.assertTrue(responses[-1].get_json()["frozen"])
        with self.app.app_context():
            user = User.query.get(self.user_id)
            self.assertEqual(user.otp_failed_attempts, 3)
            self.assertGreater(user.otp_locked_until, datetime.utcnow())
            self.assertIsNone(user.otp_code)

    def test_otp_helper_uses_secure_six_digit_code_and_html_escaping(self):
        with self.app.app_context():
            user = User(
                name="A&B <Test>",
                email="html@example.com",
                role="admin",
                status="aktif",
                telegram_chat_id="123456",
                telegram_username="html_test",
                otp_failed_attempts=2,
            )

            with patch(
                "app.utils.telegram_otp.send_telegram_message",
                return_value=(True, "sent"),
            ) as send_message:
                success, code = send_otp_to_user(user)

        self.assertTrue(success)
        self.assertEqual(len(generate_otp_code()), 6)
        self.assertTrue(code.isdigit())
        self.assertEqual(user.otp_failed_attempts, 2)
        message = send_message.call_args.args[1]
        self.assertIn("A&amp;B &lt;Test&gt;", message)
        self.assertEqual(send_message.call_args.kwargs["parse_mode"], "HTML")


if __name__ == "__main__":
    unittest.main(verbosity=2)
