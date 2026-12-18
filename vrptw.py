from dataclasses import dataclass
from math import hypot, isfinite
from random import Random


@dataclass(frozen=True)
class Customer:
    x: float
    y: float
    demand: float
    ready: float
    due: float
    service: float = 0.0


@dataclass(frozen=True)
class Solution:
    routes: tuple[tuple[int, ...], ...]
    distance: float

    @property
    def score(self):
        return len(self.routes), self.distance


def summarize_solution(routes, customers, capacity):
    """Return route_count, customer_count, and load_utilizations in a dict.

    Routes use unique customer indices > 0; index 0 is the depot.
    Empty routes count with 0.0 utilization; overloads may exceed 1.0.
    Invalid numeric/index types raise TypeError; invalid values, duplicate
    indices, or nonfinite loads/utilizations raise ValueError.
    """
    if isinstance(capacity, bool) or not isinstance(capacity, (int, float)):
        raise TypeError("Capacity must be an int or float")
    if (isinstance(capacity, float) and not isfinite(capacity)) or capacity <= 0:
        raise ValueError("Capacity must be finite and positive")

    customers = tuple(customers)
    if not customers:
        raise ValueError("At least a depot is required")
    for customer in customers:
        demand = customer.demand
        if isinstance(demand, bool) or not isinstance(demand, (int, float)):
            raise TypeError("Demand must be an int or float")
        if (isinstance(demand, float) and not isfinite(demand)) or demand < 0:
            raise ValueError("Demand must be finite and nonnegative")
    if customers[0].demand != 0:
        raise ValueError("Depot demand must be zero")

    routes = tuple(tuple(route) for route in routes)
    seen = set()
    utilizations = []
    for route in routes:
        load = 0
        for index in route:
            if isinstance(index, bool) or not isinstance(index, int):
                raise TypeError("Route indices must be integers")
            if index <= 0 or index >= len(customers):
                raise ValueError("Route index out of range")
            if index in seen:
                raise ValueError("Duplicate customer index")
            seen.add(index)
            try:
                load += customers[index].demand
            except OverflowError as error:
                raise ValueError("Route load must be finite") from error
            if isinstance(load, float) and not isfinite(load):
                raise ValueError("Route load must be finite")
        try:
            utilization = load / capacity
        except OverflowError as error:
            raise ValueError("Route utilization must be finite") from error
        if not isfinite(utilization):
            raise ValueError("Route utilization must be finite")
        utilizations.append(utilization)
    return {
        "route_count": len(routes),
        "customer_count": len(seen),
        "load_utilizations": utilizations,
    }


def find_unserved_customers(routes, customers):
    """Return sorted unserved indices, counts, and coverage without mutation.

    Only customer count matters. Reject noninteger/bool indices with TypeError,
    and empty customers, out-of-range indices, or duplicates with ValueError.
    """
    customers = tuple(customers)
    if not customers:
        raise ValueError("At least a depot is required")

    seen = set()
    for route in routes:
        for index in route:
            if isinstance(index, bool) or not isinstance(index, int):
                raise TypeError("Route indices must be integers")
            if index <= 0 or index >= len(customers):
                raise ValueError("Route index out of range")
            if index in seen:
                raise ValueError("Duplicate customer index")
            seen.add(index)

    n = len(customers) - 1
    unserved = [index for index in range(1, len(customers)) if index not in seen]
    return {
        "unserved": unserved,
        "served_count": len(seen),
        "unserved_count": len(unserved),
        "coverage_ratio": len(seen) / n if n else 1.0,
    }


def compute_route_round_trip_distance(route, customers) -> float:
    """Return depot-to-route-to-depot Euclidean distance using only coordinates.

    Route indices must be unique integers > 0, excluding bools. Invalid index
    types raise TypeError; missing depot, invalid indices, and duplicates raise
    ValueError. Inputs may be iterables and are not modified.
    """
    customers = tuple(customers)
    if not customers:
        raise ValueError("At least a depot is required")
    route = tuple(route)
    seen = set()
    for index in route:
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("Route indices must be integers")
        if index <= 0 or index >= len(customers):
            raise ValueError("Route index out of range")
        if index in seen:
            raise ValueError("Duplicate customer index")
        seen.add(index)

    if not route:
        return 0.0
    depot = previous = customers[0]
    distance = 0.0
    for index in route:
        customer = customers[index]
        distance += hypot(customer.x - previous.x, customer.y - previous.y)
        previous = customer
    return distance + hypot(depot.x - previous.x, depot.y - previous.y)


def inspect_route_timing(route, customers):
    """Inspect service-start windows and depot return without changing inputs.

    All customers' timing fields are validated, including unvisited customers.
    Demand and depot service do not affect timing. Invalid types raise TypeError;
    invalid values, indices, and nonfinite calculations raise ValueError.
    """
    customers = tuple(customers)
    route = tuple(route)
    if not customers:
        raise ValueError("At least a depot is required")

    def finite(value):
        try:
            value = float(value)
        except OverflowError as error:
            raise ValueError("Timing values must be finite") from error
        if not isfinite(value):
            raise ValueError("Timing values must be finite")
        return value

    timing = []
    for customer in customers:
        values = []
        for field in ("x", "y", "ready", "due", "service"):
            value = getattr(customer, field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("Timing fields must be ints or floats")
            finite(value)
            values.append(value)
        if customer.service < 0 or customer.ready > customer.due:
            raise ValueError("Invalid service or time window")
        timing.append(tuple(values))

    seen = set()
    for index in route:
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("Route indices must be integers")
        if index <= 0 or index >= len(customers):
            raise ValueError("Route index out of range")
        if index in seen:
            raise ValueError("Duplicate customer index")
        seen.add(index)

    if not route:
        return {
            "stops": [],
            "return_time": float(timing[0][2]),
            "total_wait": 0.0,
            "feasible": True,
        }

    def distance(a, b):
        try:
            return finite(hypot(a[0] - b[0], a[1] - b[1]))
        except OverflowError as error:
            raise ValueError("Route distance must be finite") from error

    depot = timing[0]
    time, previous = finite(depot[2]), depot
    stops, total_wait, feasible = [], 0.0, True
    for index in route:
        customer = timing[index]
        arrival = finite(time + distance(customer, previous))
        wait = max(0.0, finite(customer[2] - arrival))
        start = finite(max(arrival, customer[2]))
        finish = finite(start + customer[4])
        total_wait = finite(total_wait + wait)
        stops.append({
            "customer": index,
            "arrival": arrival,
            "wait": wait,
            "start": start,
            "finish": finish,
        })
        feasible = feasible and start <= customer[3]
        time, previous = finish, customer
    return_time = finite(time + distance(previous, depot))
    return {
        "stops": stops,
        "return_time": return_time,
        "total_wait": total_wait,
        "feasible": feasible and return_time <= depot[3],
    }


def compute_route_slack(route, customers):
    """Return service-start and depot-return slacks without changing inputs.

    Validate all customers' timing fields, but ignore demand and depot service
    in the schedule. Invalid types raise TypeError; invalid values, indices,
    and nonfinite calculations raise ValueError.
    """
    customers = tuple(customers)
    route = tuple(route)
    if not customers:
        raise ValueError("At least a depot is required")

    def finite(value):
        try:
            value = float(value)
        except OverflowError as error:
            raise ValueError("Timing values must be finite") from error
        if not isfinite(value):
            raise ValueError("Timing values must be finite")
        return value

    for customer in customers:
        for field in ("x", "y", "ready", "due", "service"):
            value = getattr(customer, field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("Timing fields must be ints or floats")
            finite(value)
        if customer.service < 0 or customer.ready > customer.due:
            raise ValueError("Invalid service or time window")

    seen = set()
    for index in route:
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("Route indices must be integers")
        if index <= 0 or index >= len(customers):
            raise ValueError("Route index out of range")
        if index in seen:
            raise ValueError("Duplicate customer index")
        seen.add(index)

    def distance(a, b):
        return finite(hypot(a.x - b.x, a.y - b.y))

    depot = customers[0]
    slacks = []
    try:
        if not route:
            # Subtract before float conversion to preserve small integer gaps.
            depot_slack = finite(depot.due - depot.ready)
        else:
            time, previous = finite(depot.ready), depot
            for index in route:
                customer = customers[index]
                arrival = finite(time + distance(previous, customer))
                start = finite(max(arrival, customer.ready))
                time = finite(start + customer.service)
                slacks.append(finite(customer.due - start))
                previous = customer
            return_time = finite(time + distance(previous, depot))
            depot_slack = finite(depot.due - return_time)
    except OverflowError as error:
        raise ValueError("Route calculations must be finite") from error
    min_slack = min(slacks + [depot_slack])
    return {
        "customer_slacks": slacks,
        "depot_slack": depot_slack,
        "min_slack": min_slack,
        "feasible": min_slack >= 0,
    }


def compute_route_distance_breakdown(route, customers):
    """Return ordered leg distances and outbound, return, and total distances.

    Validate every customer's coordinates, including unvisited customers, but
    ignore all other fields. Invalid types raise TypeError; invalid values,
    indices, duplicates, and nonfinite calculations raise ValueError.
    """
    customers = tuple(customers)
    route = tuple(route)
    if not customers:
        raise ValueError("At least a depot is required")

    def finite(value):
        try:
            value = float(value)
        except OverflowError as error:
            raise ValueError("Route distances must be finite") from error
        if not isfinite(value):
            raise ValueError("Route distances must be finite")
        return value

    for customer in customers:
        for field in ("x", "y"):
            value = getattr(customer, field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("Coordinates must be ints or floats")
            finite(value)

    seen = set()
    for index in route:
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("Route indices must be integers")
        if index <= 0 or index >= len(customers):
            raise ValueError("Route index out of range")
        if index in seen:
            raise ValueError("Duplicate customer index")
        seen.add(index)

    def distance(a, b):
        # Preserve small differences between large integer coordinates.
        return finite(hypot(a.x - b.x, a.y - b.y))

    leg_distances = []
    outbound_distance, return_distance = 0.0, 0.0
    previous = customers[0]
    try:
        for index in route:
            customer = customers[index]
            leg = distance(previous, customer)
            leg_distances.append(leg)
            outbound_distance = finite(outbound_distance + leg)
            previous = customer
        if route:
            return_distance = distance(previous, customers[0])
            leg_distances.append(return_distance)
        total_distance = finite(outbound_distance + return_distance)
    except OverflowError as error:
        raise ValueError("Route distances must be finite") from error
    return {
        "leg_distances": leg_distances,
        "outbound_distance": outbound_distance,
        "return_distance": return_distance,
        "total_distance": total_distance,
    }


def compute_route_load_profile(route, customers, capacity):
    """Return ordered cumulative loads, total, remaining capacity, and feasibility.

    Validate every demand, including depot and unvisited customers; ignore all
    other customer fields. Invalid types raise TypeError; invalid values,
    indices, duplicates, and nonfinite calculations raise ValueError.
    Overloads are reported, not rejected.
    """
    customers = tuple(customers)
    route = tuple(route)
    if not customers:
        raise ValueError("At least a depot is required")

    def finite(value):
        try:
            value = float(value)
        except OverflowError as error:
            raise ValueError("Load values must be finite") from error
        if not isfinite(value):
            raise ValueError("Load values must be finite")
        return value

    if isinstance(capacity, bool) or not isinstance(capacity, (int, float)):
        raise TypeError("Capacity must be an int or float")
    finite(capacity)
    if capacity <= 0:
        raise ValueError("Capacity must be positive")
    for customer in customers:
        demand = customer.demand
        if isinstance(demand, bool) or not isinstance(demand, (int, float)):
            raise TypeError("Demand must be an int or float")
        finite(demand)
        if demand < 0:
            raise ValueError("Demand must be nonnegative")
    if customers[0].demand != 0:
        raise ValueError("Depot demand must be zero")

    seen = set()
    cumulative_loads = []
    load = 0
    try:
        for index in route:
            if isinstance(index, bool) or not isinstance(index, int):
                raise TypeError("Route indices must be integers")
            if index <= 0 or index >= len(customers):
                raise ValueError("Route index out of range")
            if index in seen:
                raise ValueError("Duplicate customer index")
            seen.add(index)
            # Preserve integer accumulation until the float output boundary.
            load += customers[index].demand
            cumulative_loads.append(finite(load))
        total_load = finite(load)
        remaining_capacity = finite(capacity - total_load)
    except OverflowError as error:
        raise ValueError("Load calculations must be finite") from error
    return {
        "cumulative_loads": cumulative_loads,
        "total_load": total_load,
        "remaining_capacity": remaining_capacity,
        "feasible": total_load <= capacity,
    }


def solve_vrptw(customers, capacity, population=60, generations=120,
                local_steps=8, seed=42):
    """customers[0] is the depot; time windows constrain service start."""
    customers = tuple(customers)
    if not customers:
        raise ValueError("At least a depot is required")
    if not isfinite(capacity) or capacity <= 0:
        raise ValueError("Capacity must be finite and positive")
    if population < 4 or generations < 0 or local_steps < 0:
        raise ValueError("Invalid search parameters")
    for c in customers:
        values = (c.x, c.y, c.demand, c.ready, c.due, c.service)
        if not all(isfinite(v) for v in values):
            raise ValueError("Customer fields must be finite")
        if c.demand < 0 or c.service < 0 or c.ready > c.due:
            raise ValueError("Invalid demand, service, or time window")
    if customers[0].demand != 0 or customers[0].service != 0:
        raise ValueError("Depot demand and service must be zero")

    n = len(customers) - 1
    distances = [
        [hypot(a.x - b.x, a.y - b.y) for b in customers]
        for a in customers
    ]
    depot = customers[0]
    rng = Random(seed)

    def decode(order):
        routes, route = [], []
        total, route_distance, load = 0.0, 0.0, 0.0
        time, previous = depot.ready, 0
        for index in order:
            c = customers[index]
            start = max(time + distances[previous][index], c.ready)
            finish = start + c.service
            feasible = (
                load + c.demand <= capacity
                and start <= c.due
                and finish + distances[index][0] <= depot.due
            )
            if not feasible:
                if not route:
                    raise ValueError(f"Customer {index} cannot be served")
                routes.append(tuple(route))
                total += route_distance + distances[previous][0]
                route, load, route_distance = [], 0.0, 0.0
                previous = 0
                start = max(depot.ready + distances[0][index], c.ready)
                finish = start + c.service
                if (c.demand > capacity or start > c.due
                        or finish + distances[index][0] > depot.due):
                    raise ValueError(f"Customer {index} cannot be served")
            route.append(index)
            load += c.demand
            route_distance += distances[previous][index]
            time, previous = finish, index
        if route:
            routes.append(tuple(route))
            total += route_distance + distances[previous][0]
        return Solution(tuple(routes), total)

    for index in range(1, n + 1):
        decode([index])
    if n == 0:
        return Solution((), 0.0)

    def crossover(a, b):
        if n < 2:
            return a[:]
        left, right = sorted(rng.sample(range(n), 2))
        right += 1
        child = [None] * n
        child[left:right] = a[left:right]
        used = set(a[left:right])
        remaining = [v for v in b[right:] + b[:right] if v not in used]
        positions = list(range(right, n)) + list(range(left))
        for position, value in zip(positions, remaining):
            child[position] = value
        return child

    def improve(order):
        best_order, best = order, decode(order)
        if n < 2:
            return best_order, best
        for _ in range(local_steps):
            candidate = best_order[:]
            i, j = sorted(rng.sample(range(n), 2))
            if rng.random() < 0.5:
                candidate[i], candidate[j] = candidate[j], candidate[i]
            else:
                candidate[i:j + 1] = reversed(candidate[i:j + 1])
            result = decode(candidate)
            if result.score < best.score:
                best_order, best = candidate, result
        return best_order, best

    base = list(range(1, n + 1))
    pool = [base, sorted(base, key=lambda i: customers[i].due)]
    while len(pool) < population:
        order = base[:]
        rng.shuffle(order)
        pool.append(order)
    ranked = [(order, decode(order)) for order in pool]

    def select():
        contestants = rng.sample(ranked, 3)
        return min(contestants, key=lambda item: item[1].score)[0]

    for _ in range(generations):
        ranked.sort(key=lambda item: item[1].score)
        next_generation = ranked[:2]
        while len(next_generation) < population:
            child = crossover(select(), select())
            if n >= 2 and rng.random() < 0.25:
                i, j = rng.sample(range(n), 2)
                child[i], child[j] = child[j], child[i]
            next_generation.append(improve(child))
        ranked = next_generation
    return min(ranked, key=lambda item: item[1].score)[1]


if __name__ == "__main__":
    customers = [
        Customer(0, 0, 0, 0, 200),
        Customer(2, 3, 4, 0, 30, 2),
        Customer(5, 4, 5, 10, 50, 2),
        Customer(8, 1, 3, 0, 60, 3),
        Customer(7, 7, 6, 20, 80, 2),
        Customer(1, 8, 4, 0, 70, 2),
        Customer(-3, 6, 5, 15, 90, 3),
        Customer(-6, 2, 3, 0, 60, 2),
        Customer(-5, -4, 6, 20, 100, 2),
        Customer(0, -6, 4, 0, 80, 3),
        Customer(4, -5, 5, 10, 90, 2),
        Customer(9, -3, 3, 30, 110, 2),
        Customer(-8, -1, 4, 0, 90, 2),
    ]
    result = solve_vrptw(customers, capacity=15)
    print(f"Vehicles: {len(result.routes)}")
    print(f"Distance: {result.distance:.2f}")
    for vehicle, route in enumerate(result.routes, 1):
        print(f"Vehicle {vehicle}: " + " -> ".join(map(str, (0, *route, 0))))
