import googlemaps
from ortools.constraint_solver import routing_enums_pb2
from ortools.constraint_solver import pywrapcp
from datetime import datetime, timedelta
from .models import routesolver_collection, orders_collection, customer_collection, vehicle_collection, cancelled_invoices
from ..helper.serializer import json_serialize
from decouple import config
from bson import ObjectId
import requests
import json


class VRPSolver:
    BIG_CITY_ORDER_THRESHOLD = 15
    BIG_CITY_WEIGHT_THRESHOLD = 1500
    SMALL_CITY_NEAR_THRESHOLD = 50_000

    def __init__(self, invoice_date, mile_range, max_orders, route_length, service_time, day_of_week):
        clean_date = invoice_date.split('T')[0]
        self.start_day = datetime.strptime(clean_date, "%Y-%m-%d")
        self.end_day = self.start_day + timedelta(days=1)
        self.start_cancelled_ot_day = self.start_day - timedelta(days=4)
        self.invoice_date = invoice_date
        self.mile_range = int(mile_range)
        self.max_orders = int(max_orders)
        self.route_length = int(route_length)
        self.SERVICE_TIME = int(int(service_time) * 60)
        self.day_of_week = int(day_of_week)

    def seconds_to_time(self, seconds):
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        return f"{hours:02d}:{minutes:02d}"

    def format_travel_time(self, seconds):
        return f"{seconds // 60}min" if seconds < 3600 else f"{seconds // 3600}h {(seconds % 3600) // 60}m"

    def get_distance_matrix(self, locations):
        osrm_url = "http://localhost:6000/table/v1/driving/"
        coordinates = ';'.join([f"{lon},{lat}" for lat, lon in locations])
        url = f"{osrm_url}{coordinates}?annotations=distance,duration"
        result = requests.get(url)
        if result.status_code != 200:
            raise ValueError(f"failed to get distance, location not found: {result.status_code}")
        data = result.json()
        if "distances" not in data or "durations" not in data:
            raise ValueError("Missing distance/duration from osrm response")
        distance_matrix = [
            [int(cell) if cell is not None else 0 for cell in row]
            for row in data["distances"]
        ]
        time_matrix = [
            [int(cell) if cell is not None else 0 for cell in row]
            for row in data["durations"]
        ]
        return distance_matrix, time_matrix

    def _city_of(self, customer_data):
        for key in ('city', 'town', 'city_name', 'address_city'):
            val = customer_data.get(key)
            if val and str(val).strip():
                return str(val).strip().lower()
        addr = customer_data.get('address', '')
        if addr and ',' in addr:
            return addr.split(',')[-1].strip().lower()
        return 'unknown'

    def group_orders_by_city(self, orders, customers):
        city_groups = {}
        for idx, order in enumerate(orders):
            cust = customers.get(str(order['customer']), {})
            city = self._city_of(cust)
            weight = sum(
                int(item.get('weight_kg', 1)) * int(item.get('quantity', 1))
                for item in order.get('items', [])
            )
            grp = city_groups.setdefault(city, {'orders': [], 'weight': 0, 'count': 0, 'city': city})
            grp['orders'].append((idx, order, weight))
            grp['weight'] += weight
            grp['count'] += 1
        return city_groups

    def classify_cities(self, city_groups):
        big, small = [], []
        for city, grp in city_groups.items():
            if grp['count'] > self.BIG_CITY_ORDER_THRESHOLD or grp['weight'] > self.BIG_CITY_WEIGHT_THRESHOLD:
                grp['category'] = 'big'
                big.append(grp)
            else:
                grp['category'] = 'small'
                small.append(grp)
        big.sort(key=lambda g: (g['weight'], g['count']), reverse=True)
        small.sort(key=lambda g: (g['weight'], g['count']), reverse=True)
        return big, small

    def _cluster_small_cities(self, small, city_groups, distance_matrix, max_cluster_weight):
        def city_nodes(city_key):
            return [idx + 1 for idx, _o, _w in city_groups[city_key]['orders']]

        def city_anchor(city_key):
            nodes = city_nodes(city_key)
            return nodes[0] if nodes else None

        def city_distance(a, b):
            if distance_matrix is None:
                return 0
            na = city_anchor(a)
            nb = city_anchor(b)
            if na is None or nb is None:
                return 0
            nodes_a = city_nodes(a)
            nodes_b = city_nodes(b)
            return min(distance_matrix[x][y] for x in nodes_a for y in nodes_b)

        remaining = list(small) 
        clusters = []

        while remaining:
            seed = remaining.pop(0)
            cluster = {
                'cities': [seed['city']],
                'orders': list(seed['orders']),
                'weight': seed['weight'],
                'count': seed['count'],
                'anchor': seed['city'],
            }
            changed = True
            while changed and remaining:
                changed = False
                best_i, best_d = None, None
                for i, cand in enumerate(remaining):
                    if cluster['weight'] + cand['weight'] > max_cluster_weight:
                        continue
                    d = city_distance(cluster['anchor'], cand['city'])
                    if d > self.SMALL_CITY_NEAR_THRESHOLD:
                        continue
                    if best_d is None or d < best_d:
                        best_i, best_d = i, d
                if best_i is not None:
                    cand = remaining.pop(best_i)
                    cluster['cities'].append(cand['city'])
                    cluster['orders'].extend(cand['orders'])
                    cluster['weight'] += cand['weight']
                    cluster['count'] += cand['count']
                    changed = True
            clusters.append(cluster)

        return clusters

    def assign_cities_to_vehicles(self, city_groups, vehicle_details,
                                  orders=None, customers=None, distance_matrix=None,
                                  orders_index_offset=1):
        big, small = self.classify_cities(city_groups)
        vehicle_order = sorted(
            range(len(vehicle_details)),
            key=lambda i: vehicle_details[i]['capacity'],
            reverse=True
        )
        assignments = {}
        vehicle_meta = {
            vid: {'cities': [], 'weight': 0, 'count': 0, 'capacity': vehicle_details[vid]['capacity']}
            for vid in range(len(vehicle_details))
        }
        big_city_vans = set()

        def remaining_capacity(vid):
            return vehicle_meta[vid]['capacity'] - vehicle_meta[vid]['weight']

        def has_big_city(vid):
            return any(
                city_groups[c]['category'] == 'big'
                for c in vehicle_meta[vid]['cities']
                if c in city_groups
            )

        def place_city(grp, vid):
            for order_idx, order, weight in grp['orders']:
                assignments[order_idx] = vid
                vehicle_meta[vid]['weight'] += weight
                vehicle_meta[vid]['count'] += 1
            vehicle_meta[vid]['cities'].append(grp['city'])

        def place_cluster(cluster, vid):
            for city_key in cluster['cities']:
                place_city(city_groups[city_key], vid)

        def order_node(order_idx):
            return order_idx + 1

        def city_nodes(city_key):
            nodes = []
            for idx, _order, _w in city_groups.get(city_key, {}).get('orders', []):
                nodes.append(order_node(idx))
            return nodes

        def city_centroid_node(city_key):
            nodes = city_nodes(city_key)
            return nodes[0] if nodes else None

        def van_anchor_node(vid):
            if not vehicle_meta[vid]['cities']:
                return None
            return city_centroid_node(vehicle_meta[vid]['cities'][0])

        def distance_city_to_van(city_key, vid):
            if distance_matrix is None:
                return 0
            anchor = van_anchor_node(vid)
            if anchor is None:
                anchor = 0
            src_nodes = city_nodes(city_key)
            if not src_nodes:
                return 0
            return min(distance_matrix[anchor][n] for n in src_nodes)

        def distance_cluster_to_van(cluster, vid):
            if not cluster['cities']:
                return 0
            return min(distance_city_to_van(c, vid) for c in cluster['cities'])

        def van_sort_key_for_cluster(cluster):
            def key(vid):
                d = distance_cluster_to_van(cluster, vid)
                is_empty = 0 if not vehicle_meta[vid]['cities'] else 1
                return (d, is_empty, vehicle_meta[vid]['capacity'])
            return key

        for grp in big:
            print(f"\n[BIG CITY] {grp['city']} | weight={grp['weight']} kg | orders={grp['count']}")
            placed = False

            candidate_vids = sorted(
                [vid for vid in range(len(vehicle_details))
                 if vid not in big_city_vans and not vehicle_meta[vid]['cities']],
                key=lambda vid: vehicle_meta[vid]['capacity']
            )
            for vid in candidate_vids:
                if remaining_capacity(vid) >= grp['weight']:
                    place_city(grp, vid)
                    big_city_vans.add(vid)
                    placed = True
                    break
            if placed:
                continue

            pending = list(grp['orders'])
            split_order = sorted(
                [vid for vid in range(len(vehicle_details))
                 if vid not in big_city_vans and not has_big_city(vid)],
                key=lambda vid: vehicle_meta[vid]['capacity'],
                reverse=True
            )
            for vid in split_order:
                if not pending:
                    break
                cap_left = remaining_capacity(vid)
                if cap_left <= 0:
                    continue
                take, rest = [], []
                for item in pending:
                    if item[2] <= cap_left:
                        take.append(item)
                        cap_left -= item[2]
                    else:
                        rest.append(item)
                if take:
                    sub = {'city': grp['city'], 'orders': take,
                           'weight': sum(x[2] for x in take),
                           'count': len(take), 'category': grp['category']}
                    place_city(sub, vid)
                    big_city_vans.add(vid)
                pending = rest
            if pending:
                vid = split_order[0] if split_order else vehicle_order[0]
                sub = {'city': grp['city'], 'orders': pending,
                       'weight': sum(x[2] for x in pending),
                       'count': len(pending), 'category': grp['category']}
                place_city(sub, vid)
                big_city_vans.add(vid)

        max_van_cap = max(vehicle_meta[vid]['capacity'] for vid in vehicle_meta) if vehicle_meta else 0
        clusters = self._cluster_small_cities(small, city_groups, distance_matrix, max_van_cap)

        for cl in clusters:
            if cl['count'] == 0:
                continue

            geo_sorted_vans = sorted(vehicle_order, key=van_sort_key_for_cluster(cl))
            if distance_matrix is not None:
                prox = ", ".join(
                    f"V{vid}(d={distance_cluster_to_van(cl, vid)}, "
                    f"free={remaining_capacity(vid)})"
                    for vid in geo_sorted_vans
                )

            placed = False
            for vid in geo_sorted_vans:
                if vehicle_meta[vid]['cities'] and remaining_capacity(vid) >= cl['weight']:
                    place_cluster(cl, vid)
                    placed = True
                    break
            if placed:
                continue

            for vid in geo_sorted_vans:
                if not vehicle_meta[vid]['cities'] and remaining_capacity(vid) >= cl['weight']:
                    place_cluster(cl, vid)
                    placed = True
                    break
            if placed:
                continue

            for city_key in cl['cities']:
                city_grp = city_groups[city_key]
                city_sorted_vans = sorted(
                    vehicle_order,
                    key=lambda vid: (
                        distance_city_to_van(city_key, vid),
                        0 if not vehicle_meta[vid]['cities'] else 1,
                        vehicle_meta[vid]['capacity'],
                    )
                )
                city_placed = False
                for vid in city_sorted_vans:
                    if remaining_capacity(vid) >= city_grp['weight']:
                        place_city(city_grp, vid)
                        city_placed = True
                        break
                if city_placed:
                    continue

                pending = list(city_grp['orders'])
                for vid in city_sorted_vans:
                    if not pending:
                        break
                    cap_left = remaining_capacity(vid)
                    if cap_left <= 0:
                        continue
                    take, rest = [], []
                    for item in pending:
                        if item[2] <= cap_left:
                            take.append(item)
                            cap_left -= item[2]
                        else:
                            rest.append(item)
                    if take:
                        sub = {'city': city_grp['city'], 'orders': take,
                               'weight': sum(x[2] for x in take),
                               'count': len(take), 'category': city_grp['category']}
                        place_city(sub, vid)
                    pending = rest
                if pending:
                    vid = city_sorted_vans[0]
                    sub = {'city': city_grp['city'], 'orders': pending,
                           'weight': sum(x[2] for x in pending),
                           'count': len(pending), 'category': city_grp['category']}
                    place_city(sub, vid)

        for vid in vehicle_order:
            m = vehicle_meta[vid]
            tag = " [DEDICATED-BIG]" if vid in big_city_vans else ""

        return assignments, vehicle_meta

    def get_orders_for_routing(self):
        orders_raw = list(orders_collection.find(
            {'invoice_date': {'$gte': self.start_day, '$lt': self.end_day}, 'in_person': False},
            {'_id': 1, 'ot_date': 1, 'delivery_status': 1, 'items.weight_kg': 1,
             'items.quantity': 1, 'customer': 1, 'priority_value': 1}
        ))
        cancelled_customers = list(cancelled_invoices.find(
            {'ot_date': {'$gte': self.start_cancelled_ot_day, '$lt': self.end_day}},
            {'customer': 1, '_id': 0, 'ot_date': 1}
        ))
        cancelled_set = {(doc['customer'], doc['ot_date']) for doc in cancelled_customers}
        filtered_orders = [
            order for order in orders_raw
            if (order['customer'], order['ot_date']) not in cancelled_set
        ]

        customer_orders = {}
        for order in filtered_orders:
            customer_id = str(order['customer'])
            if customer_id not in customer_orders:
                customer_orders[customer_id] = {
                    '_id': f"combined_{customer_id}",
                    'customer': order['customer'],
                    'items': [],
                    'priority_value': order.get('priority_value', 0),
                    'original_orders': []
                }
            customer_orders[customer_id]['items'].extend(order.get('items', []))
            customer_orders[customer_id]['original_orders'].append(order['_id'])
        orders = list(customer_orders.values())
        if not orders:
            raise ValueError("no order found for the invoice date")

        customer_ids = [order['customer'] for order in orders if 'customer' in order]
        customers = {
            str(cust['_id']): cust
            for cust in customer_collection.find({'_id': {'$in': customer_ids}})
        }
        vehicles = list(vehicle_collection.find({'availability': 'available'}))
        if not vehicles:
            raise ValueError("vehicles are not available for orders")
        for veh in vehicles:
            if 'capacity' not in veh or veh['capacity'] is None:
                raise ValueError(f"vehicle {veh.get('name')} is missing capacity information")

        vehicle_details = [{
            '_id': str(veh['_id']),
            'name': veh['name'],
            'capacity': int(veh['capacity']),
            'current_location': '55.84869, -4.21531',
            'status': veh['status'],
        } for veh in vehicles]

        depot_location_str = vehicle_details[0]['current_location']
        depot_location = tuple(map(float, depot_location_str.split(',')))
        locations = [depot_location]
        demand = [0]
        customer_id_to_index = {}
        vehicle_capacities = [veh['capacity'] for veh in vehicle_details]
        time_windows = [(0, 86400)]
        priority_weight = []

        original_orders_mapping = {}
        for i, order in enumerate(orders):
            total_weight_kg = sum(
                int(item.get('weight_kg', 1)) * int(item.get('quantity', 1))
                for item in order.get('items', [])
            )
            customer_data = customers.get(str(order['customer']), {})
            if not customer_data:
                raise ValueError(f"customer not found for order {order['_id']}")
            current_customer = customer_data.get('customer_name')

            latitude = customer_data.get('latitude')
            longitude = customer_data.get('longitude')
            if latitude is None or longitude is None:
                raise ValueError(f"missing map location for {customer_data['customer_name']}")
            locations.append((float(latitude), float(longitude)))
            latitude_float = float(latitude)
            longitude_float = float(longitude)
            if not (49.9 <= latitude_float <= 60.9 and -8.6 <= longitude_float <= 1.8):
                raise ValueError(f"{current_customer} location could not find in map")
            demand.append(total_weight_kg)
            customer_id_to_index[customer_data['_id']] = i + 1

            original_orders_mapping[i + 1] = order.get('original_orders', [order['_id']])
            start_time_array = customer_data.get('business_start_hour', [])
            if start_time_array and 0 <= self.day_of_week < len(start_time_array):
                start_time_str = start_time_array[self.day_of_week]
            else:
                start_time_str = "15:00"
            end_time_array = customer_data.get('business_close_hour', [])
            if end_time_array and 0 <= self.day_of_week < len(end_time_array):
                end_time_str = end_time_array[self.day_of_week]
            else:
                end_time_str = "22:00"
            try:
                start_time = datetime.strptime(start_time_str, "%H:%M")
            except ValueError:
                start_time = datetime.strptime("12:00", "%H:%M")
            try:
                end_time = datetime.strptime(end_time_str, "%H:%M")
            except ValueError:
                end_time = datetime.strptime("23:59", "%H:%M")
            second_start = (start_time - datetime.strptime("00:00", "%H:%M")).seconds
            second_end = (end_time - datetime.strptime("00:00", "%H:%M")).seconds
            if second_end < second_start:
                second_end += 86000
            time_windows.append((second_start, second_end))
            priority_weight.append(order.get('priority_value'))

        distance_matrix, time_matrix = self.get_distance_matrix(locations)
        return {
            'depot_index': 0,
            'distance_matrix': distance_matrix,
            'time_matrix': time_matrix,
            'vehicle_capacities': vehicle_capacities,
            'demand': demand,
            'locations': locations,
            'num_vehicles': len(vehicles),
            'customer_id_to_index': customer_id_to_index,
            'vehicle_details': vehicle_details,
            'orders': orders,
            'customers': customers,
            'time_windows': time_windows,
            'priority_weight': priority_weight,
            'original_orders_mapping': original_orders_mapping,
        }

    def solve_vrp(self, depot_index, distance_matrix, vehicle_capacities, demands,
                  num_vehicles, time_windows, time_matrix, priority_weight,
                  locked_assignments=None):
        num_nodes = len(distance_matrix)
        assert num_nodes > 0, "Distance matrix is empty"
        for row in distance_matrix:
            assert len(row) == num_nodes, "Distance matrix is not square"

        manager = pywrapcp.RoutingIndexManager(len(distance_matrix), num_vehicles, depot_index)
        routing = pywrapcp.RoutingModel(manager)

        def distance_callback(from_index, to_index):
            try:
                from_node = manager.IndexToNode(from_index)
                to_node = manager.IndexToNode(to_index)
                return distance_matrix[from_node][to_node]
            except OverflowError as oe:
                print(f"overflow error in index conversion: {oe}")
                raise ValueError("invalid index type")
            except IndexError as ie:
                print(f"index error: {ie}")
                raise ValueError('reset customer address on map')

        transit_callback_index = routing.RegisterTransitCallback(distance_callback)
        routing.SetArcCostEvaluatorOfAllVehicles(transit_callback_index)

        def demand_callback(from_index):
            from_node = manager.IndexToNode(from_index)
            return demands[from_node]

        demand_callback_index = routing.RegisterUnaryTransitCallback(demand_callback)
        routing.AddDimensionWithVehicleCapacity(
            demand_callback_index, 0, vehicle_capacities, True, 'Capacity'
        )

        def count_callback(from_index):
            from_node = manager.IndexToNode(from_index)
            return 0 if from_node == depot_index else 1

        count_callback_index = routing.RegisterUnaryTransitCallback(count_callback)
        routing.AddDimensionWithVehicleCapacity(
            count_callback_index, 0, [self.max_orders] * num_vehicles, True, 'OrderCount',
        )
        routing.AddDimension(
            transit_callback_index, 0, self.mile_range * 1600, True, 'Distance',
        )

        SERVICE_TIME = self.SERVICE_TIME

        def time_callback(from_index, to_index):
            from_node = manager.IndexToNode(from_index)
            to_node = manager.IndexToNode(to_index)
            service_time = SERVICE_TIME if from_node != depot_index else 0
            return time_matrix[from_node][to_node] + service_time

        time_callback_index = routing.RegisterTransitCallback(time_callback)
        routing.AddDimension(
            time_callback_index, 20 * 60, 24 * 3600, False, 'Time',
        )
        time_dimension = routing.GetDimensionOrDie('Time')
        for i, time_window in enumerate(time_windows):
            if i == depot_index:
                continue
            index = manager.NodeToIndex(i)
            time_dimension.CumulVar(index).SetRange(time_window[0], time_window[1])

        max_route_duration = self.route_length * 3600
        for vehicle_id in range(num_vehicles):
            start_idx = routing.Start(vehicle_id)
            end_idx = routing.End(vehicle_id)
            solver = routing.solver()
            route_duration = (
                time_dimension.CumulVar(end_idx) - time_dimension.CumulVar(start_idx)
            )
            solver.Add(route_duration <= max_route_duration)

        for node in range(1, len(distance_matrix)):
            raw_priority = priority_weight[node - 1] if (node - 1) < len(priority_weight) else 0
            try:
                priority = int(raw_priority)
            except (TypeError, ValueError):
                priority = 10
            if priority >= 1000:
                penalty = 10000000000000000
            elif priority >= 100:
                penalty = 1000000000000000
            else:
                penalty = 100000000000000
            routing.AddDisjunction([manager.NodeToIndex(node)], penalty)

        if locked_assignments:
            for order_idx, vehicle_id in locked_assignments.items():
                node = order_idx + 1
                if 0 < node < len(distance_matrix) and 0 <= vehicle_id < num_vehicles:
                    routing.SetAllowedVehiclesForIndex([vehicle_id], manager.NodeToIndex(node))

        search_parameters = pywrapcp.DefaultRoutingSearchParameters()
        search_parameters.first_solution_strategy = (
            routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
        )
        search_parameters.local_search_metaheuristic = (
            routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
        )
        search_parameters.time_limit.seconds = 50
        search_parameters.lns_time_limit.seconds = 30
        solution = routing.SolveWithParameters(search_parameters)

        solution_data = {'routes': [], 'total_distance': 0}
        if solution:
            solution_data['total_distance'] = solution.ObjectiveValue()
            time_dimension = routing.GetDimensionOrDie('Time')

            for vehicle_id in range(num_vehicles):
                index = routing.Start(vehicle_id)
                route = []
                route_distance = 0
                route_details = []
                start_time = solution.Min(time_dimension.CumulVar(routing.Start(vehicle_id)))
                route_details.append({
                    'node': manager.IndexToNode(index),
                    'type': 'depot',
                    'departure_time': start_time,
                    'arrival_time': 0,
                    'travel_time': 0,
                    'distance': 0
                })

                while not routing.IsEnd(index):
                    node = manager.IndexToNode(index)
                    route.append(node)
                    next_index = solution.Value(routing.NextVar(index))
                    next_node = manager.IndexToNode(next_index)
                    route_distance += routing.GetArcCostForVehicle(index, next_index, vehicle_id)
                    arrival_time = solution.Min(time_dimension.CumulVar(next_index))
                    travel_time = time_matrix[node][next_node]
                    distance = distance_matrix[node][next_node]

                    if next_node != depot_index:
                        actual_arrival = arrival_time - SERVICE_TIME
                    else:
                        actual_arrival = arrival_time

                    route_details.append({
                        'node': next_node,
                        'type': 'depot' if next_node == depot_index else 'customer',
                        'arrival_time': actual_arrival,
                        'departure_time': arrival_time,
                        'travel_time': travel_time,
                        'distance': distance,
                    })
                    index = next_index

                route.append(manager.IndexToNode(index))
                solution_data['routes'].append({
                    'vehicle_id': vehicle_id,
                    'route': route,
                    'route_detail': route_details,
                    'distance': route_distance
                })
        return solution_data

    def generate_routing_solutions(self):
        vrp_data = self.get_orders_for_routing()

        city_groups = self.group_orders_by_city(vrp_data['orders'], vrp_data['customers'])
        locked_assignments, vehicle_meta = self.assign_cities_to_vehicles(
            city_groups,
            vrp_data['vehicle_details'],
            orders=vrp_data['orders'],
            customers=vrp_data['customers'],
            distance_matrix=vrp_data['distance_matrix'],
        )

        print(f"[INFO] Locked {len(locked_assignments)} orders to vehicles before VRP solve.")

        solution = self.solve_vrp(
            vrp_data['depot_index'],
            vrp_data['distance_matrix'],
            vrp_data['vehicle_capacities'],
            vrp_data['demand'],
            vrp_data['num_vehicles'],
            vrp_data['time_windows'],
            vrp_data['time_matrix'],
            vrp_data['priority_weight'],
            locked_assignments=locked_assignments,
        )

        mapped_solution = {
            "solution_id": f"SOL_{datetime.now().strftime('%Y%m%d%H%M%S')}",
            'date': self.start_day,
            'total_distance': round(solution['total_distance'] / 1600, 2),
            'vehicle_routes': []
        }

        for route in solution['routes']:
            if len(route['route_detail']) <= 2:
                continue
            vehicle_id = route['vehicle_id']
            vehicle = vrp_data['vehicle_details'][vehicle_id]
            total_weight = 0
            for stop in route['route_detail']:
                if stop['type'] == 'customer':
                    node = stop['node']
                    if node != vrp_data['depot_index']:
                        total_weight += vrp_data['demand'][node]

            route_details = {
                'vehicle_id': ObjectId(vehicle['_id']),
                'stops': [],
                'distance_veh_km': round(route['distance'] / 1600, 2),
                'total_weight_kg_veh': total_weight,
                'cities': vehicle_meta.get(vehicle_id, {}).get('cities', []),
                'city_category': sorted({
                    city_groups[c]['category']
                    for c in vehicle_meta.get(vehicle_id, {}).get('cities', [])
                    if c in city_groups
                }),
            }

            for i, stop in enumerate(route['route_detail']):
                stop_index = stop['node']
                if stop_index == vrp_data['depot_index']:
                    is_final_depot = (i == len(route['route_detail']) - 1)
                    location_ary = vrp_data['locations'][stop_index]
                    location_string = f"{location_ary[0]},{location_ary[1]}"
                    if is_final_depot:
                        adjusted_arrival = stop['arrival_time'] - self.SERVICE_TIME
                        route_details['stops'].append({
                            'type': 'depot',
                            'location': location_string,
                            'address': "Depot Location",
                            'departure_time': self.seconds_to_time(stop['departure_time']),
                            'arrival_time': self.seconds_to_time(adjusted_arrival),
                            'travel_time': self.format_travel_time(stop['travel_time']),
                            'distance': round(stop['distance'] / 1600, 2),
                        })
                    else:
                        route_details['stops'].append({
                            'type': 'depot',
                            'location': location_string,
                            'address': "Depot Location",
                            'departure_time': self.seconds_to_time(stop['departure_time']),
                            'arrival_time': self.seconds_to_time(stop['arrival_time']),
                            'travel_time': self.format_travel_time(stop['travel_time']),
                            'distance': round(stop['distance'] / 1600, 2),
                        })
                else:
                    order_index = stop_index - 1
                    order = vrp_data['orders'][order_index]
                    customer_id = str(order['customer'])
                    customer = vrp_data['customers'].get(customer_id)
                    if customer:
                        latitude = customer.get('latitude')
                        longitude = customer.get('longitude')
                        location_str = f"{latitude},{longitude}"
                        stop_weight = vrp_data['demand'][stop_index]
                        city = self._city_of(customer)
                        grp = city_groups.get(city, {})
                        route_details['stops'].append({
                            'type': 'delivery',
                            'order_id': order['_id'],
                            'original_order_ids': vrp_data['original_orders_mapping'].get(stop_index, []),
                            'customer_id': customer['_id'],
                            'customer_name': customer['customer_name'],
                            'address': customer['address'],
                            'location': location_str,
                            'arrival_time': self.seconds_to_time(stop['arrival_time']),
                            'travel_time': self.format_travel_time(stop['travel_time']),
                            'distance': round(stop['distance'] / 1600, 2),
                            'departure_time': self.seconds_to_time(stop['departure_time']),
                            'order_weight': stop_weight,
                            'city': city,
                            'city_category': grp.get('category', 'small'),
                        })

            route_details['zone'] = f"Zone - {len(mapped_solution['vehicle_routes']) + 1}"
            mapped_solution['vehicle_routes'].append(route_details)

        vehicle_collection.update_many({}, {'$set': {'status': 'unassigned'}})
        for veh in mapped_solution['vehicle_routes']:
            vehicle_collection.update_one(
                {'_id': ObjectId(veh['vehicle_id'])},
                {'$set': {'status': 'assigned'}}
            )

        mapped_solution['vehicle_routes'].insert(0, {
            "distance_veh_km": 0,
            "total_weight_kg_veh": 0,
            "zone": "Zone - Office",
            "vehicle_id": ObjectId("659419c572707b2a064b1788"),
            "stops": [{
                "type": "depot",
                "location": "55.84869,-4.21531",
                "address": "Spice Direct Office",
                "arrival_time": "00:00",
                "departure_time": "00:00",
                "travel_time": "0min",
                "distance": 0
            }]
        })

        routesolver_collection.insert_one(mapped_solution)

        for rte in mapped_solution['vehicle_routes']:
            zone = rte.get("zone")
            if not zone:
                continue
            for stop_index, stp in enumerate(rte['stops']):
                original_order_ids = stp.get("original_order_ids", [])
                if original_order_ids:
                    for order_id in original_order_ids:
                        orders_collection.update_one(
                            {"_id": order_id},
                            {"$set": {"zone": f"{zone}({stop_index})"}}
                        )
                else:
                    order_id = stp.get("order_id")
                    if order_id:
                        orders_collection.update_one(
                            {"_id": order_id},
                            {"$set": {"zone": f"{zone}({stop_index})"}}
                        )
        return []