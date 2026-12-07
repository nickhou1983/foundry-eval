from math import hypot
from random import Random
import unittest

from vrptw import Customer, solve_vrptw


class VrpTests(unittest.TestCase):
    def test_search_preserves_feasibility_and_elites(self):
        rng = Random(17)
        for count in (0, 1, 2, 8, 20):
            with self.subTest(count=count):
                customers = [Customer(0, 0, 0, 5, 200)] + [
                    Customer(
                        rng.uniform(-10, 10), rng.uniform(-10, 10),
                        rng.randint(1, 8), rng.uniform(10, 30), 100, 2,
                    )
                    for _ in range(count)
                ]
                options = dict(capacity=15, population=10, seed=42)
                result = solve_vrptw(customers, generations=15, **options)
                visited = [i for route in result.routes for i in route]
                self.assertEqual(sorted(visited), list(range(1, count + 1)))
                distance = 0.0
                for route in result.routes:
                    time, load, previous = customers[0].ready, 0, 0
                    for index in (*route, 0):
                        a, b = customers[previous], customers[index]
                        leg = hypot(a.x - b.x, a.y - b.y)
                        distance += leg
                        time = max(time + leg, b.ready)
                        self.assertLessEqual(time, b.due)
                        time += b.service
                        load += b.demand
                        previous = index
                    self.assertLessEqual(load, 15)
                self.assertAlmostEqual(distance, result.distance)
                self.assertEqual(
                    result, solve_vrptw(customers, generations=15, **options),
                )
                initial = solve_vrptw(customers, generations=0, **options)
                self.assertLessEqual(result.score, initial.score)

    def test_waiting_and_depot_return_boundary(self):
        customers = [
            Customer(0, 0, 0, 5, 17),
            Customer(3, 0, 2, 10, 10, 4),
        ]
        result = solve_vrptw(customers, 2, generations=0)
        self.assertEqual(result.routes, ((1,),))
        self.assertEqual(result.distance, 6)
        with self.assertRaisesRegex(ValueError, "Customer 1"):
            solve_vrptw([Customer(0, 0, 0, 5, 16), customers[1]], 2)

    def test_impossible_customer_is_rejected(self):
        for customer in (
            Customer(6, 0, 1, 0, 9),
            Customer(1, 0, 3, 0, 10),
            Customer(2, 0, 1, 0, 1),
        ):
            with self.subTest(customer=customer):
                with self.assertRaisesRegex(ValueError, "Customer 1"):
                    solve_vrptw([Customer(0, 0, 0, 0, 10), customer], 2)


if __name__ == "__main__":
    unittest.main()
