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
