from dataclasses import replace
from math import hypot
import unittest

from vrptw import (
    Customer, compute_route_slack, inspect_route_timing, solve_vrptw,
    summarize_solution,
)


class SolveVrptwTests(unittest.TestCase):
    def setUp(self):
        self.depot = Customer(0, 0, 0, 0, 100)

    def test_depot_only_returns_empty_solution(self):
        result = solve_vrptw([self.depot], capacity=1, population=4)
        self.assertEqual(result.routes, ())
        self.assertEqual(result.distance, 0.0)

    def test_empty_input_and_invalid_capacity_are_rejected(self):
        with self.assertRaises(ValueError):
            solve_vrptw([], capacity=1)
        for capacity in (0, -1, float("inf"), float("-inf"), float("nan")):
            with self.subTest(capacity=capacity):
                with self.assertRaises(ValueError):
                    solve_vrptw([self.depot], capacity=capacity)

    def test_invalid_search_parameters_are_rejected(self):
        for options in (
            {"population": 3},
            {"generations": -1},
            {"local_steps": -1},
        ):
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    solve_vrptw([self.depot], capacity=1, **options)

    def test_nonfinite_customer_fields_are_rejected(self):
        customer = Customer(1, 0, 1, 0, 10)
        for field in ("x", "y", "demand", "ready", "due", "service"):
            for value in (float("inf"), float("-inf"), float("nan")):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ValueError):
                        solve_vrptw(
                            [self.depot, replace(customer, **{field: value})],
                            capacity=2,
                        )

    def test_invalid_customer_and_depot_constraints_are_rejected(self):
        customer = Customer(1, 0, 1, 0, 10)
        for changes in (
            {"demand": -1},
            {"service": -1},
            {"ready": 11},
        ):
            with self.subTest(customer_changes=changes):
                with self.assertRaises(ValueError):
                    solve_vrptw(
                        [self.depot, replace(customer, **changes)], capacity=2,
                    )
        for changes in ({"demand": 1}, {"service": 1}):
            with self.subTest(depot_changes=changes):
                with self.assertRaises(ValueError):
                    solve_vrptw([replace(self.depot, **changes)], capacity=2)

    def test_single_customer_search_includes_round_trip_distance(self):
        customers = [self.depot, Customer(3, 4, 1, 0, 10)]
        for local_steps in (0, 2):
            with self.subTest(local_steps=local_steps):
                result = solve_vrptw(
                    customers, capacity=1, population=4,
                    generations=3, local_steps=local_steps,
                )
                self.assertEqual(result.routes, ((1,),))
                self.assertAlmostEqual(result.distance, 10.0)

    def test_capacity_boundary_controls_route_splitting(self):
        customers = [
            self.depot,
            Customer(1, 0, 2, 0, 100),
            Customer(2, 0, 3, 0, 100),
        ]
        for capacity, vehicle_count, distance in ((5, 1, 4.0), (4, 2, 6.0)):
            with self.subTest(capacity=capacity):
                result = solve_vrptw(
                    customers, capacity, population=4, generations=0,
                )
                self.assertEqual(len(result.routes), vehicle_count)
                self.assertEqual(
                    sorted(i for route in result.routes for i in route), [1, 2],
                )
                for route in result.routes:
                    self.assertLessEqual(
                        sum(customers[i].demand for i in route), capacity,
                    )
                self.assertAlmostEqual(result.distance, distance)

    def test_waiting_service_start_and_depot_return_boundaries(self):
        customers = [
            Customer(0, 0, 0, 5, 17),
            Customer(3, 0, 2, 10, 10, 4),
        ]
        result = solve_vrptw(customers, 2, population=4, generations=0)
        self.assertEqual(result.routes, ((1,),))
        self.assertAlmostEqual(result.distance, 6.0)
        with self.assertRaisesRegex(ValueError, "Customer 1"):
            solve_vrptw(
                [replace(customers[0], due=16), customers[1]], capacity=2,
            )

    def test_service_time_forces_separate_routes_for_identical_customers(self):
        customers = [
            self.depot,
            Customer(1, 0, 1, 1, 1, 2),
            Customer(1, 0, 1, 1, 1, 2),
        ]
        result = solve_vrptw(
            customers, capacity=2, population=4, generations=3, local_steps=2,
        )
        self.assertEqual(sorted(result.routes), [(1,), (2,)])
        self.assertAlmostEqual(result.distance, 4.0)

    def test_depot_closing_time_can_force_separate_routes(self):
        customers = [
            replace(self.depot, due=7),
            Customer(3, 0, 1, 0, 100),
            Customer(-3, 0, 1, 0, 100),
        ]
        result = solve_vrptw(
            customers, capacity=2, population=4, generations=0,
        )
        self.assertEqual(sorted(result.routes), [(1,), (2,)])
        self.assertAlmostEqual(result.distance, 12.0)

    def test_individually_infeasible_customer_is_identified(self):
        for customer in (
            Customer(1, 0, 3, 0, 10),
            Customer(2, 0, 1, 0, 1),
            Customer(3, 0, 1, 0, 10, 5),
        ):
            with self.subTest(customer=customer):
                with self.assertRaisesRegex(ValueError, "Customer 2"):
                    solve_vrptw(
                        [
                            replace(self.depot, due=10),
                            Customer(0, 0, 1, 0, 10),
                            customer,
                        ],
                        capacity=2,
                    )

    def test_seeded_search_preserves_feasibility_and_initial_best(self):
        customers = [
            replace(self.depot, ready=2, due=40),
            Customer(3, 4, 2, 10, 15, 2),
            Customer(-3, 4, 2, 8, 18, 1),
            Customer(0, -4, 3, 5, 20, 2),
            Customer(0, -4, 0, 5, 20, 0),
            Customer(4, 0, 1, 12, 25, 1),
        ]
        options = dict(capacity=4, population=8, local_steps=3, seed=17)
        initial = solve_vrptw(customers, generations=0, **options)
        result = solve_vrptw(iter(customers), generations=6, **options)
        self.assertEqual(
            result, solve_vrptw(customers, generations=6, **options),
        )
        self.assertLessEqual(result.score, initial.score)
        visited = [index for route in result.routes for index in route]
        self.assertEqual(sorted(visited), list(range(1, len(customers))))
        distance = 0.0
        for route in result.routes:
            self.assertTrue(route)
            self.assertLessEqual(sum(customers[i].demand for i in route), 4)
            time = customers[0].ready
            previous = customers[0]
            for index in (*route, 0):
                customer = customers[index]
                leg = hypot(customer.x - previous.x, customer.y - previous.y)
                distance += leg
                time = max(time + leg, customer.ready)
                self.assertLessEqual(time, customer.due)
                time += customer.service
                previous = customer
        self.assertAlmostEqual(result.distance, distance)


class SummarizeSolutionTests(unittest.TestCase):
    def setUp(self):
        self.customers = [
            Customer(0, 0, 0, 0, 100),
            Customer(1, 0, 1.25, 0, 100),
            Customer(2, 0, 2.5, 0, 100),
            Customer(3, 0, 0, 0, 100),
            Customer(4, 0, 4, 0, 100),
        ]

    def test_multiple_routes_preserve_order_and_fractional_utilization(self):
        result = summarize_solution([[2, 1], [4]], self.customers, 2.5)
        self.assertEqual(result, {
            "route_count": 2,
            "customer_count": 3,
            "load_utilizations": [1.5, 1.6],
        })

    def test_empty_routes_depot_only_and_zero_demand(self):
        for routes, customers, expected in (
            ([], self.customers, []),
            ([], self.customers[:1], []),
            ([[], []], self.customers[:1], [0.0, 0.0]),
            ([[], [3], []], self.customers, [0.0, 0.0, 0.0]),
        ):
            with self.subTest(routes=routes, customers=customers):
                self.assertEqual(summarize_solution(routes, customers, 2), {
                    "route_count": len(routes),
                    "customer_count": sum(map(len, routes)),
                    "load_utilizations": expected,
                })

    def test_generators_and_mutable_inputs(self):
        routes = [[2, 1], [], [3]]
        original_routes = [route[:] for route in routes]
        original_customers = self.customers[:]
        expected = {
            "route_count": 3,
            "customer_count": 3,
            "load_utilizations": [0.75, 0.0, 0.0],
        }
        self.assertEqual(summarize_solution(routes, self.customers, 5), expected)
        self.assertEqual(routes, original_routes)
        self.assertEqual(self.customers, original_customers)
        self.assertEqual(summarize_solution(
            (iter(route) for route in routes), iter(self.customers), 5,
        ), expected)

    def test_duplicate_and_invalid_indices(self):
        for routes in ([[1, 1]], [[1], [1]], [[0]], [[-1]], [[5]]):
            with self.subTest(routes=routes):
                with self.assertRaises(ValueError):
                    summarize_solution(routes, self.customers, 5)
        for index in (True, False, 1.0, "1", None):
            with self.subTest(index=index):
                with self.assertRaises(TypeError):
                    summarize_solution([[index]], self.customers, 5)

    def test_invalid_capacity(self):
        for capacity in (True, False, "5", None, complex(5)):
            with self.subTest(capacity=capacity):
                with self.assertRaises(TypeError):
                    summarize_solution([], self.customers, capacity)
        for capacity in (0, 0.0, -1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(capacity=capacity):
                with self.assertRaises(ValueError):
                    summarize_solution([], self.customers, capacity)

    def test_invalid_demands_include_unused_customers_and_depot(self):
        for index in (0, 1):
            for demand in (True, False, "1", None, complex(1)):
                with self.subTest(index=index, demand=demand):
                    customers = self.customers[:]
                    customers[index] = replace(customers[index], demand=demand)
                    with self.assertRaises(TypeError):
                        summarize_solution([], customers, 5)
            for demand in (-1, float("nan"), float("inf"), float("-inf")):
                with self.subTest(index=index, demand=demand):
                    customers = self.customers[:]
                    customers[index] = replace(customers[index], demand=demand)
                    with self.assertRaises(ValueError):
                        summarize_solution([], customers, 5)
        with self.assertRaises(ValueError):
            summarize_solution([], [replace(self.customers[0], demand=1)], 5)
        with self.assertRaises(ValueError):
            summarize_solution([], iter(()), 5)

    def test_unrelated_fields_and_feasibility_are_not_validated(self):
        customers = [
            replace(customer, x=float("nan"), y=None, ready=10, due=-1,
                    service=-5)
            for customer in self.customers
        ]
        self.assertEqual(summarize_solution([[4]], customers, 2), {
            "route_count": 1,
            "customer_count": 1,
            "load_utilizations": [2.0],
        })

    def test_load_and_utilization_overflow(self):
        customers = [
            self.customers[0],
            replace(self.customers[1], demand=1e308),
            replace(self.customers[2], demand=1e308),
        ]
        for routes, capacity in (([[1, 2]], 1e308), ([[1]], 1e-308)):
            with self.subTest(routes=routes, capacity=capacity):
                with self.assertRaises(ValueError):
                    summarize_solution(routes, customers, capacity)

    def test_integration_with_solve_vrptw(self):
        solution = solve_vrptw(
            self.customers, capacity=5, population=4, generations=0,
        )
        self.assertEqual(
            summarize_solution(solution.routes, self.customers, 5),
            {
                "route_count": len(solution.routes),
                "customer_count": len(self.customers) - 1,
                "load_utilizations": [
                    sum(self.customers[i].demand for i in route) / 5
                    for route in solution.routes
                ],
            },
        )


class InspectRouteTimingTests(unittest.TestCase):
    def setUp(self):
        self.customers = [
            Customer(0, 0, 0, 2, 100),
            Customer(6, 8, 1, 25, 30, 3),
            Customer(3, 4, 1, 10, 15, 2),
        ]

    def test_ordered_stops_waiting_service_and_return(self):
        self.assertEqual(inspect_route_timing([2, 1], self.customers), {
            "stops": [
                {"customer": 2, "arrival": 7.0, "wait": 3.0,
                 "start": 10.0, "finish": 12.0},
                {"customer": 1, "arrival": 17.0, "wait": 8.0,
                 "start": 25.0, "finish": 28.0},
            ],
            "return_time": 38.0,
            "total_wait": 11.0,
            "feasible": True,
        })

    def test_empty_routes_and_exact_output_types(self):
        for customers in (self.customers, self.customers[:1]):
            with self.subTest(customers=customers):
                result = inspect_route_timing([], customers)
                self.assertEqual(result, {
                    "stops": [], "return_time": 2.0,
                    "total_wait": 0.0, "feasible": True,
                })
                self.assertIs(type(result["return_time"]), float)
                self.assertIs(type(result["total_wait"]), float)
                self.assertIs(type(result["feasible"]), bool)
        ready = 2 ** 53 + 3
        result = inspect_route_timing([], [Customer(0, 0, 0, ready, ready)])
        self.assertEqual(result, {
            "stops": [], "return_time": float(ready),
            "total_wait": 0.0, "feasible": True,
        })
        self.assertIs(type(result["return_time"]), float)
        self.assertIs(type(result["total_wait"]), float)
        self.assertIs(type(result["feasible"]), bool)
        result = inspect_route_timing([2, 1], self.customers)
        self.assertIs(type(result["feasible"]), bool)
        for value in (result["return_time"], result["total_wait"]):
            self.assertIs(type(value), float)
        for stop in result["stops"]:
            self.assertIs(type(stop["customer"]), int)
            for field in ("arrival", "wait", "start", "finish"):
                self.assertIs(type(stop[field]), float)

    def test_zero_distance_negative_coordinates_and_times(self):
        customers = [
            Customer(-3, -4, 0, -5, -5),
            Customer(-3, -4, 1, -5, -5, 0),
        ]
        self.assertEqual(inspect_route_timing((1,), tuple(customers)), {
            "stops": [
                {"customer": 1, "arrival": -5.0, "wait": 0.0,
                 "start": -5.0, "finish": -5.0},
            ],
            "return_time": -5.0, "total_wait": 0.0, "feasible": True,
        })

    def test_inclusive_windows_constrain_start_not_finish(self):
        customers = [
            Customer(0, 0, 0, 2, 17),
            Customer(3, 4, 1, 10, 10, 2),
        ]
        result = inspect_route_timing([1], customers)
        self.assertTrue(result["feasible"])
        self.assertEqual(result["stops"][0]["start"], customers[1].due)
        self.assertGreater(result["stops"][0]["finish"], customers[1].due)
        self.assertEqual(result["return_time"], customers[0].due)
        late_return = inspect_route_timing(
            [1], [replace(customers[0], due=16), customers[1]],
        )
        self.assertFalse(late_return["feasible"])
        self.assertEqual(late_return["stops"], result["stops"])

    def test_large_integer_coordinates_preserve_small_distances(self):
        offset = 10 ** 20
        customers = [
            Customer(offset, offset, 0, 0, 10),
            Customer(offset + 3, offset + 4, 1, 0, 5),
        ]
        self.assertEqual(inspect_route_timing([1], customers), {
            "stops": [
                {"customer": 1, "arrival": 5.0, "wait": 0.0,
                 "start": 5.0, "finish": 5.0},
            ],
            "return_time": 10.0, "total_wait": 0.0, "feasible": True,
        })

    def test_customer_lateness_preserves_remaining_stops_and_wait(self):
        customers = self.customers[:]
        customers[2] = replace(customers[2], ready=0, due=6)
        self.assertEqual(inspect_route_timing([2, 1], customers), {
            "stops": [
                {"customer": 2, "arrival": 7.0, "wait": 0.0,
                 "start": 7.0, "finish": 9.0},
                {"customer": 1, "arrival": 14.0, "wait": 11.0,
                 "start": 25.0, "finish": 28.0},
            ],
            "return_time": 38.0, "total_wait": 11.0, "feasible": False,
        })

    def test_iterables_inputs_and_results_are_independent(self):
        route = [2, 1]
        original_route, original_customers = route[:], self.customers[:]
        expected = inspect_route_timing(route, self.customers)
        self.assertEqual(
            inspect_route_timing(iter(route), iter(self.customers)), expected,
        )
        self.assertEqual(
            inspect_route_timing(tuple(route), tuple(self.customers)), expected,
        )
        result = inspect_route_timing(route, self.customers)
        result["stops"][0]["arrival"] = -999.0
        result["stops"].clear()
        self.assertEqual(inspect_route_timing(route, self.customers), expected)
        self.assertEqual(route, original_route)
        self.assertEqual(self.customers, original_customers)

    def test_invalid_field_types_include_depot_and_unused_customers(self):
        for index in range(len(self.customers)):
            for field in ("x", "y", "ready", "due", "service"):
                for value in (True, False, "1", None, complex(1)):
                    with self.subTest(index=index, field=field, value=value):
                        customers = self.customers[:]
                        customers[index] = replace(
                            customers[index], **{field: value},
                        )
                        for route in ([], [2, 1]):
                            with self.assertRaises(TypeError):
                                inspect_route_timing(route, customers)

    def test_invalid_field_values_include_depot_and_unused_customers(self):
        for index in range(len(self.customers)):
            for field in ("x", "y", "ready", "due", "service"):
                for value in (float("nan"), float("inf"), float("-inf")):
                    with self.subTest(index=index, field=field, value=value):
                        customers = self.customers[:]
                        customers[index] = replace(
                            customers[index], **{field: value},
                        )
                        for route in ([], [2, 1]):
                            with self.assertRaises(ValueError):
                                inspect_route_timing(route, customers)
            for changes in ({"service": -1}, {"ready": 101}, {"due": -1}):
                with self.subTest(index=index, changes=changes):
                    customers = self.customers[:]
                    customers[index] = replace(customers[index], **changes)
                    for route in ([], [2, 1]):
                        with self.assertRaises(ValueError):
                            inspect_route_timing(route, customers)

    def test_empty_customers_and_invalid_route_indices(self):
        with self.assertRaises(ValueError):
            inspect_route_timing([], iter(()))
        for index in (True, False, 1.0, "1", None):
            with self.subTest(index=index):
                with self.assertRaises(TypeError):
                    inspect_route_timing([index], self.customers)
        for route in ([0], [-1], [3], [100], [1, 1], [2, 1, 2]):
            with self.subTest(route=route):
                with self.assertRaises(ValueError):
                    inspect_route_timing(route, self.customers)

    def test_demand_is_ignored_and_depot_service_is_not_applied(self):
        expected = inspect_route_timing([2, 1], self.customers)
        for demand in (True, False, "invalid", None, complex(1), -1,
                       float("nan"), float("inf"), float("-inf"), 10 ** 400):
            with self.subTest(demand=demand):
                customers = [
                    replace(customer, demand=demand)
                    for customer in self.customers
                ]
                customers[0] = replace(customers[0], service=99)
                self.assertEqual(
                    inspect_route_timing([2, 1], customers), expected,
                )
                self.assertEqual(
                    inspect_route_timing([], customers)["return_time"], 2.0,
                )

    def test_huge_integers_and_nonfinite_calculations_raise_value_error(self):
        for index in range(len(self.customers)):
            for field in ("x", "y", "ready", "due", "service"):
                with self.subTest(index=index, field=field):
                    customers = self.customers[:]
                    customers[index] = replace(
                        customers[index], **{field: 10 ** 400},
                    )
                    with self.assertRaises(ValueError):
                        inspect_route_timing([], customers)
        # Coordinate subtraction, hypot, arrival, wait, finish, return, total wait.
        cases = [
            [Customer(-10 ** 308, 0, 0, 0, 1e308),
             Customer(10 ** 308, 0, 1, 0, 1e308)],
            [Customer(-1e308, 0, 0, 0, 1e308),
             Customer(1e308, 0, 1, 0, 1e308)],
            [Customer(0, 0, 0, 0, 1e308),
             Customer(1.3e308, 1.3e308, 1, 0, 1e308)],
            [Customer(0, 0, 0, 1e308, 1e308),
             Customer(1e308, 0, 1, 0, 1e308)],
            [Customer(0, 0, 0, -1e308, 1e308),
             Customer(0, 0, 1, 1e308, 1e308)],
            [Customer(0, 0, 0, 0, 1e308),
             Customer(0, 0, 1, 1e308, 1e308, 1e308)],
            [Customer(0, 0, 0, 0, 1e308),
             Customer(1e308, 0, 1, 0, 1e308)],
            [Customer(0, 0, 0, -1e308, 1e308),
             Customer(0, 0, 1, 0, 1e308),
             Customer(0, 0, 1, 1e308, 1e308)],
        ]
        for index, customers in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaises(ValueError):
                    inspect_route_timing(range(1, len(customers)), customers)


class ComputeRouteSlackTests(unittest.TestCase):
    def setUp(self):
        self.customers = [
            Customer(0, 0, 0, 2, 100),
            Customer(6, 8, 1, 25, 30, 3),
            Customer(3, 4, 1, 10, 15, 2),
        ]

    def test_ordered_travel_waiting_service_and_nonzero_departure(self):
        # Starts: 10, 25; finishes: 12, 28; return: 38.
        self.assertEqual(compute_route_slack([2, 1], self.customers), {
            "customer_slacks": [5.0, 5.0], "depot_slack": 62.0,
            "min_slack": 5.0, "feasible": True,
        })
        # Reversing the route starts at 25, 33 and returns at 40.
        self.assertEqual(compute_route_slack([1, 2], self.customers), {
            "customer_slacks": [5.0, -18.0], "depot_slack": 60.0,
            "min_slack": -18.0, "feasible": False,
        })

    def test_negative_customer_slack_does_not_stop_route(self):
        customers = self.customers[:]
        customers[2] = replace(customers[2], ready=0, due=6)
        self.assertEqual(compute_route_slack([2, 1], customers), {
            "customer_slacks": [-1.0, 5.0], "depot_slack": 62.0,
            "min_slack": -1.0, "feasible": False,
        })

    def test_zero_boundary_and_return_only_lateness(self):
        customers = [
            Customer(0, 0, 0, 2, 17),
            Customer(3, 4, 1, 10, 10, 2),
        ]
        self.assertEqual(compute_route_slack([1], customers), {
            "customer_slacks": [0.0], "depot_slack": 0.0,
            "min_slack": 0.0, "feasible": True,
        })
        customers[0] = replace(customers[0], due=16)
        self.assertEqual(compute_route_slack([1], customers), {
            "customer_slacks": [0.0], "depot_slack": -1.0,
            "min_slack": -1.0, "feasible": False,
        })

    def test_empty_route_depot_only_and_integer_gap_precision(self):
        for customers, slack in (
            (self.customers, 98.0),
            (self.customers[:1], 98.0),
            ([Customer(0, 0, 0, 2 ** 53 + 3, 2 ** 53 + 4)], 1.0),
            ([Customer(0, 0, 0, -5, -5)], 0.0),
        ):
            with self.subTest(customers=customers):
                result = compute_route_slack([], customers)
                self.assertEqual(result, {
                    "customer_slacks": [], "depot_slack": slack,
                    "min_slack": slack, "feasible": True,
                })
                self.assertIs(type(result["depot_slack"]), float)
                self.assertIs(type(result["min_slack"]), float)

    def test_negative_coordinates_times_zero_distance_and_output_types(self):
        result = compute_route_slack([1], [
            Customer(-3, -4, 0, -5, -5),
            Customer(-3, -4, 1, -5, -5),
        ])
        self.assertEqual(result, {
            "customer_slacks": [0.0], "depot_slack": 0.0,
            "min_slack": 0.0, "feasible": True,
        })
        self.assertIs(type(result), dict)
        self.assertIs(type(result["customer_slacks"]), list)
        self.assertIs(type(result["feasible"]), bool)
        for value in (result["customer_slacks"] +
                      [result["depot_slack"], result["min_slack"]]):
            self.assertIs(type(value), float)

    def test_generators_inputs_and_results_are_independent(self):
        route = [2, 1]
        original_route, original_customers = route[:], self.customers[:]
        expected = {
            "customer_slacks": [5.0, 5.0], "depot_slack": 62.0,
            "min_slack": 5.0, "feasible": True,
        }
        self.assertEqual(compute_route_slack(
            (index for index in route),
            (customer for customer in self.customers),
        ), expected)
        first = compute_route_slack(route, self.customers)
        second = compute_route_slack(tuple(route), tuple(self.customers))
        first["customer_slacks"][0] = -999.0
        first["customer_slacks"].clear()
        first["depot_slack"] = -999.0
        self.assertEqual(second, expected)
        self.assertEqual(compute_route_slack(route, self.customers), expected)
        self.assertEqual(route, original_route)
        self.assertEqual(self.customers, original_customers)

    def test_invalid_field_types_including_unvisited_customers(self):
        for index in range(3):  # depot, visited, unvisited
            for field in ("x", "y", "ready", "due", "service"):
                for value in (True, False, "1", None, complex(1)):
                    with self.subTest(index=index, field=field, value=value):
                        customers = self.customers[:]
                        customers[index] = replace(
                            customers[index], **{field: value},
                        )
                        with self.assertRaises(TypeError):
                            compute_route_slack([1], customers)

    def test_nonfinite_fields_including_unvisited_customers(self):
        for index in range(3):
            for field in ("x", "y", "ready", "due", "service"):
                for value in (float("nan"), float("inf"), float("-inf")):
                    with self.subTest(index=index, field=field, value=value):
                        customers = self.customers[:]
                        customers[index] = replace(
                            customers[index], **{field: value},
                        )
                        with self.assertRaises(ValueError):
                            compute_route_slack([1], customers)

    def test_invalid_service_windows_and_empty_customers(self):
        with self.assertRaises(ValueError):
            compute_route_slack([], iter(()))
        for index in range(3):
            for changes in ({"service": -1}, {"ready": 101}, {"due": -1}):
                for route in ([], [1]):
                    with self.subTest(index=index, changes=changes, route=route):
                        customers = self.customers[:]
                        customers[index] = replace(customers[index], **changes)
                        with self.assertRaises(ValueError):
                            compute_route_slack(route, customers)

    def test_invalid_indices_and_duplicates(self):
        for index in (True, False, 1.0, "1", None, complex(1)):
            with self.subTest(index=index):
                with self.assertRaises(TypeError):
                    compute_route_slack([index], self.customers)
        for route in ([0], [-1], [3], [100], [1, 1], [2, 1, 2]):
            with self.subTest(route=route):
                with self.assertRaises(ValueError):
                    compute_route_slack(route, self.customers)

    def test_demand_ignored_and_depot_service_not_applied(self):
        for demand in (True, False, "invalid", None, complex(1), -1,
                       float("nan"), float("inf"), float("-inf"), 10 ** 400):
            with self.subTest(demand=demand):
                customers = [
                    replace(customer, demand=demand)
                    for customer in self.customers
                ]
                customers[0] = replace(customers[0], service=99)
                self.assertEqual(compute_route_slack([2, 1], customers), {
                    "customer_slacks": [5.0, 5.0], "depot_slack": 62.0,
                    "min_slack": 5.0, "feasible": True,
                })
                self.assertEqual(compute_route_slack([], customers), {
                    "customer_slacks": [], "depot_slack": 98.0,
                    "min_slack": 98.0, "feasible": True,
                })

    def test_large_integer_coordinates_preserve_small_differences(self):
        offset = 10 ** 20
        self.assertEqual(compute_route_slack([1], [
            Customer(offset, offset, 0, 0, 10),
            Customer(offset + 3, offset + 4, 1, 0, 5),
        ]), {
            "customer_slacks": [0.0], "depot_slack": 0.0,
            "min_slack": 0.0, "feasible": True,
        })

    def test_unrepresentable_integer_fields(self):
        for index in range(3):
            for field in ("x", "y", "ready", "due", "service"):
                for value in (10 ** 400, -10 ** 400):
                    with self.subTest(index=index, field=field, value=value):
                        customers = self.customers[:]
                        customers[index] = replace(
                            customers[index], **{field: value},
                        )
                        with self.assertRaises(ValueError):
                            compute_route_slack([], customers)

    def test_nonfinite_distance_times_and_slack_arithmetic(self):
        cases = [
            # Integer difference overflows conversion inside hypot.
            ([Customer(-10 ** 308, 0, 0, 0, 1e308),
              Customer(10 ** 308, 0, 1, 0, 1e308)], [1]),
            # Float coordinate difference and hypot overflow respectively.
            ([Customer(-1e308, 0, 0, 0, 1e308),
              Customer(1e308, 0, 1, 0, 1e308)], [1]),
            ([Customer(0, 0, 0, 0, 1e308),
              Customer(1.3e308, 1.3e308, 1, 0, 1e308)], [1]),
            # Arrival, finish, and return overflow respectively.
            ([Customer(0, 0, 0, 1e308, 1e308),
              Customer(1e308, 0, 1, 0, 1e308)], [1]),
            ([Customer(0, 0, 0, 0, 1e308),
              Customer(0, 0, 1, 1e308, 1e308, 1e308)], [1]),
            ([Customer(0, 0, 0, 0, 1e308),
              Customer(1e308, 0, 1, 0, 1e308)], [1]),
            # Customer slack, depot slack, and empty-route slack overflow.
            ([Customer(0, 0, 0, -1e308, -1e308),
              Customer(0, 0, 1, -1e308, 1e308)], [1]),
            ([Customer(0, 0, 0, -1e308, 1e308),
              Customer(0, 0, 1, -1e308, -1e308)], [1]),
            ([Customer(0, 0, 0, -1e308, 1e308)], []),
            # Exact integer subtraction can also exceed float range.
            ([Customer(0, 0, 0, -10 ** 308, 10 ** 308)], []),
        ]
        for index, (customers, route) in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaises(ValueError):
                    compute_route_slack(route, customers)

    def test_unused_wait_overflow_does_not_reject_finite_slacks(self):
        # Waiting would overflow, but every required time and slack is finite.
        self.assertEqual(compute_route_slack([1], [
            Customer(0, 0, 0, -1e308, 1e308),
            Customer(0, 0, 1, 1e308, 1e308),
        ]), {
            "customer_slacks": [0.0], "depot_slack": 0.0,
            "min_slack": 0.0, "feasible": True,
        })


if __name__ == "__main__":
    unittest.main()
