import unittest

from eval_smoke import pass_rate


class PassRateTests(unittest.TestCase):
    def test_normal_fractions_and_endpoints(self):
        for passed, total, expected in (
            (3, 4, 0.75),
            (1, 2, 0.5),
            (0, 4, 0.0),
            (4, 4, 1.0),
        ):
            with self.subTest(passed=passed, total=total):
                result = pass_rate(passed, total)
                self.assertEqual(result, expected)
                self.assertIsInstance(result, float)

    def test_empty_sample_returns_none(self):
        self.assertIsNone(pass_rate(0, 0))

    def test_integer_subclasses_are_accepted(self):
        class Count(int):
            pass

        self.assertEqual(pass_rate(Count(3), Count(4)), 0.75)
        self.assertIsNone(pass_rate(Count(0), Count(0)))

    def test_negative_counts_are_rejected(self):
        for passed, total in ((-1, 4), (0, -1), (-1, -1)):
            with self.subTest(passed=passed, total=total):
                with self.assertRaises(ValueError):
                    pass_rate(passed, total)

    def test_passed_above_total_is_rejected(self):
        for passed, total in ((5, 4), (1, 0)):
            with self.subTest(passed=passed, total=total):
                with self.assertRaises(ValueError):
                    pass_rate(passed, total)

    def test_booleans_are_rejected_in_both_positions(self):
        for value in (True, False):
            for passed, total in ((value, 4), (0, value)):
                with self.subTest(passed=passed, total=total):
                    with self.assertRaises(TypeError):
                        pass_rate(passed, total)

    def test_nonintegers_are_rejected_in_both_positions(self):
        for value in (
            1.0, 0.5, float("nan"), float("inf"), float("-inf"), "1", None,
        ):
            for passed, total in ((value, 4), (0, value)):
                with self.subTest(passed=passed, total=total):
                    with self.assertRaises(TypeError):
                        pass_rate(passed, total)

    def test_type_validation_precedes_value_validation(self):
        for value in (True, False, 1.0, float("nan"), float("inf"), "1", None):
            for passed, total in ((-1, value), (value, -1)):
                with self.subTest(passed=passed, total=total):
                    with self.assertRaises(TypeError):
                        pass_rate(passed, total)


if __name__ == "__main__":
    unittest.main()
