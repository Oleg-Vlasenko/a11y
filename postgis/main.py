from flask import Flask, request, jsonify, send_from_directory
import psycopg2
from psycopg2.extras import RealDictCursor

app = Flask(__name__, static_folder="static", static_url_path="")

DB_CONFIG = {
    "host": "localhost",
    "port": 5432,
    "dbname": "DP",
    "user": "postgres",
    "password": "!Q@W#E4r5t6y",
}

# Режим маршрутизации:
# "point_to_point" — старый маршрут от точки А до точки В
# "nearest_stop"   — от точки А до ближайшей остановки
ROUTE_MODE = "point_to_point"

# Максимальное расстояние от исходной точки/остановки до ближайшего ребра графа, метры.
# Если привязка дальше этого расстояния — возвращаем понятную ошибку.
MAX_SNAP_DISTANCE = 30.0

EDGES_ALL = """
    SELECT id, source, target, cost, reverse_cost
    FROM "MBF".mbf_a11y_route5_graph
    WHERE COALESCE(priority, 1) = 1
"""

SQL_NEAREST = """
    SELECT id::int AS node
    FROM "MBF".mbf_a11y_route5_graph_vertices_pgr
    ORDER BY the_geom <-> ST_Transform(
        ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326),
        32636
    )
    LIMIT 1;
"""

SQL_DIJKSTRA = """
SELECT seq, node, edge, cost, agg_cost
FROM pgr_dijkstra(%(edges_sql)s, %(src)s, %(dst)s, directed := false)
ORDER BY seq;
"""

SQL_EDGE_INFO = """
    SELECT id, source, target, cost, reverse_cost,
           COALESCE(accessible, false) AS accessible,
           COALESCE(priority, 1)       AS priority,
           ST_AsGeoJSON(ST_Transform(geom, 4326))::json AS geojson
    FROM "MBF".mbf_a11y_route5_graph
    WHERE id = ANY(%(edge_ids)s);
"""


def nearest(cur, sql, pt):
    cur.execute(sql, {"lat": pt[0], "lng": pt[1]})
    row = cur.fetchone()
    return row["node"] if row else None


def dijkstra(cur, src, dst):
    """[] если src == dst, None если пути нет, иначе шаги без терминатора."""
    if src == dst:
        return []
    cur.execute(SQL_DIJKSTRA, {"edges_sql": EDGES_ALL, "src": src, "dst": dst})
    rows = cur.fetchall()
    if not rows or rows[-1]["edge"] != -1:
        return None
    return [r for r in rows if r["edge"] != -1]


def route_point_to_point(cur, a, b):
    """
    СТАРАЯ ВЕТКА: маршрут от точки А до точки В через ближайшие вершины графа.
    Логика существующего обработчика сохранена.
    """
    src_node = nearest(cur, SQL_NEAREST, a)
    dst_node = nearest(cur, SQL_NEAREST, b)
    print(f"[ROUTE] req a={a} -> src_node={src_node}, b={b} -> dst_node={dst_node}")

    if src_node is None or dst_node is None:
        print("[ROUTE] no_route: src_node or dst_node is None")
        return {
            "status": "no_route", "src_node": src_node,
            "dst_node": dst_node, "route": []
        }

    if src_node == dst_node:
        print("[ROUTE] ok: src_node == dst_node")
        return {
            "status": "ok", "length": 0.0,
            "src_node": src_node, "dst_node": dst_node, "route": []
        }

    direct = dijkstra(cur, src_node, dst_node)
    print(
        f"[ROUTE] dijkstra({src_node} -> {dst_node}) -> "
        f"{len(direct) if direct is not None else None} steps"
    )
    if direct is None:
        print(f"[ROUTE] no_route: path not found {src_node} -> {dst_node}")
        return {
            "status": "no_route", "src_node": src_node,
            "dst_node": dst_node, "route": []
        }
    segments = [("direct", direct, False)]

    # Сохранена повторная проверка из исходного обработчика.
    direct = dijkstra(cur, src_node, dst_node)
    if direct is None:
        return {
            "status": "no_route", "src_node": src_node,
            "dst_node": dst_node, "route": []
        }
    segments = [("direct", direct, False)]

    edge_ids = list({r["edge"] for _, rows, _ in segments for r in rows})
    cur.execute(SQL_EDGE_INFO, {"edge_ids": edge_ids})
    edge_info = {r["id"]: r for r in cur.fetchall()}

    route_out = []
    total_length = 0.0
    for seg_name, rows, reversed_seg in segments:
        for r in rows:
            info = edge_info.get(r["edge"])
            if not info:
                continue

            # Направление, в котором ребро посчитано dijkstra.
            forward_calc = (r["node"] == info["source"])
            # В обращённом сегменте идём по ребру в противоположную сторону.
            forward = (not forward_calc) if reversed_seg else forward_calc

            coords = info["geojson"]["coordinates"] if info["geojson"] else []
            if not forward:
                coords = list(reversed(coords))

            edge_cost = float(info["cost"] if forward_calc else info["reverse_cost"])
            total_length += edge_cost

            route_out.append({
                "edge": r["edge"],
                "segment": seg_name,
                "accessible": bool(info["accessible"]),
                "priority": float(info["priority"]),
                "cost": edge_cost,
                "coords": coords,
            })

    return {
        "status": "ok",
        "length": round(total_length, 2),
        "src_node": src_node,
        "dst_node": dst_node,
        "route": route_out,
    }


def snap_to_edge(cur, geom_sql, geom_params):
    """Находит ближайшее пешеходное ребро и положение точки на нём."""
    sql = f"""
        SELECT
            g.id AS edge_id,
            ST_LineLocatePoint(
                g.geom,
                ST_ClosestPoint(g.geom, {geom_sql})
            ) AS fraction,
            ST_Distance(g.geom, {geom_sql}) AS snap_distance
        FROM "MBF".mbf_a11y_route5_graph g
        WHERE COALESCE(g.priority, 1) = 1
        ORDER BY g.geom <-> {geom_sql}
        LIMIT 1
    """
    cur.execute(sql, geom_params)
    return cur.fetchone()


def route_nearest_stop(cur, a):
    """
    НОВАЯ ВЕТКА: маршрут от произвольной точки А до ближайшей остановки
    по сетевой стоимости пешеходного графа.
    """
    print(f"[NEAREST_STOP] request start: A(lat={a[0]}, lng={a[1]}), max_snap={MAX_SNAP_DISTANCE}m", flush=True)

    # Точка А приходит в WGS84 (lat/lng); граф и остановки хранятся в EPSG:32636.
    point_a_geom = """
        ST_Transform(
            ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326),
            32636
        )
    """
    a_snap = snap_to_edge(
        cur, point_a_geom, {"lat": a[0], "lng": a[1]}
    )

    if not a_snap:
        print("[NEAREST_STOP] A snap failed: no eligible graph edge found", flush=True)
        return {"status": "no_route", "error": "Не найдено ребро графа для точки А", "route": []}

    print(
        "[NEAREST_STOP] A snap: "
        f"edge_id={a_snap['edge_id']}, fraction={a_snap['fraction']}, "
        f"distance={a_snap['snap_distance']}m",
        flush=True,
    )

    if a_snap["snap_distance"] > MAX_SNAP_DISTANCE:
        print(
            f"[NEAREST_STOP] A snap rejected: distance={a_snap['snap_distance']}m "
            f"> max={MAX_SNAP_DISTANCE}m",
            flush=True,
        )
        return {
            "status": "snap_too_far",
            "error": "Точка А слишком далеко от пешеходного графа",
            "snap_distance": round(float(a_snap["snap_distance"]), 2),
            "max_snap_distance": MAX_SNAP_DISTANCE,
            "route": [],
        }

    # Получаем все остановки и привязываем каждую к ближайшему пешеходному ребру.
    cur.execute("""
        SELECT
            s.fid,
            s.name,
            n.edge_id,
            n.fraction,
            n.snap_distance
        FROM "MBF".mbf_a11y_tram_stops s
        CROSS JOIN LATERAL (
            SELECT
                g.id AS edge_id,
                ST_LineLocatePoint(
                    g.geom,
                    ST_ClosestPoint(g.geom, s.geom)
                ) AS fraction,
                ST_Distance(g.geom, s.geom) AS snap_distance
            FROM "MBF".mbf_a11y_route5_graph g
            WHERE COALESCE(g.priority, 1) = 1
            ORDER BY g.geom <-> s.geom
            LIMIT 1
        ) n
        WHERE s.geom IS NOT NULL
        ORDER BY s.fid
    """)
    stops = cur.fetchall()
    print(f"[NEAREST_STOP] stops fetched: count={len(stops)}", flush=True)
    for stop in stops:
        print(
            "[NEAREST_STOP] stop snap: "
            f"fid={stop['fid']}, name={stop['name']!r}, edge_id={stop['edge_id']}, "
            f"fraction={stop['fraction']}, snap_distance={stop['snap_distance']}m",
            flush=True,
        )

    if not stops:
        print("[NEAREST_STOP] no stops with non-null geometry", flush=True)
        return {"status": "no_stops", "error": "В таблице остановок нет точек", "route": []}

    far_stops = [
        {
            "fid": int(s["fid"]),
            "name": s["name"],
            "snap_distance": round(float(s["snap_distance"]), 2),
        }
        for s in stops
        if s["snap_distance"] is None or s["snap_distance"] > MAX_SNAP_DISTANCE
    ]
    if far_stops:
        print(f"[NEAREST_STOP] stops rejected as too far: {far_stops}", flush=True)
        # Не исключаем молча остановки: сообщаем, что часть точек не привязана надёжно.
        stops = [
            s for s in stops
            if s["snap_distance"] is not None
            and s["snap_distance"] <= MAX_SNAP_DISTANCE
        ]
    print(
        "[NEAREST_STOP] candidates after snap-distance filter: "
        f"{[int(s['fid']) for s in stops]}",
        flush=True,
    )

    if not stops:
        print("[NEAREST_STOP] no stops remain after snap-distance filter", flush=True)
        return {
            "status": "stops_too_far",
            "error": "Ни одна остановка не находится достаточно близко к пешеходному графу",
            "far_stops": far_stops,
            "route": [],
        }

    # Временная таблица точек для pgr_withPoints.
    # pid должны быть положительными и уникальными; виртуальные вершины — отрицательные.
    # Точка А получает pid=1, остановки — pid=1000000 + fid.
    cur.execute("""
        CREATE TEMP TABLE IF NOT EXISTS route_points (
            pid BIGINT PRIMARY KEY,
            edge_id BIGINT NOT NULL,
            fraction FLOAT8 NOT NULL,
            side CHAR(1) NOT NULL
        ) ON COMMIT DROP
    """)
    cur.execute("TRUNCATE route_points")

    cur.execute(
        "INSERT INTO route_points(pid, edge_id, fraction, side) VALUES (1, %s, %s, 'b')",
        (a_snap["edge_id"], a_snap["fraction"]),
    )

    for stop in stops:
        stop_pid = 1000000 + int(stop["fid"])
        cur.execute(
            "INSERT INTO route_points(pid, edge_id, fraction, side) VALUES (%s, %s, %s, 'b')",
            (stop_pid, stop["edge_id"], stop["fraction"]),
        )

    points_sql = """
        SELECT pid, edge_id, fraction, side
        FROM route_points
    """

    print(
        "[NEAREST_STOP] pgr_withPoints input: "
        f"A virtual_id=-1, edge_id={a_snap['edge_id']}, fraction={a_snap['fraction']}; "
        f"stops={[(int(s['fid']), -(1000000 + int(s['fid'])), int(s['edge_id']), float(s['fraction'])) for s in stops]}",
        flush=True,
    )

    # Загружаем геометрию рёбер, чтобы сформировать точные части маршрута.
    cur.execute("""
        SELECT
            id, source, target, cost, reverse_cost,
            COALESCE(accessible, false) AS accessible,
            COALESCE(priority, 1) AS priority,
            geom
        FROM "MBF".mbf_a11y_route5_graph
        WHERE COALESCE(priority, 1) = 1
    """)
    edge_info = {r["id"]: r for r in cur.fetchall()}

    # Положение каждой виртуальной вершины на её ребре.
    point_fraction = { -1: float(a_snap["fraction"]) }
    point_edge = { -1: int(a_snap["edge_id"]) }
    for stop in stops:
        virtual_id = -(1000000 + int(stop["fid"]))
        point_fraction[virtual_id] = float(stop["fraction"])
        point_edge[virtual_id] = int(stop["edge_id"])

    best = None
    best_rows = None

    for stop in stops:
        stop_pid = 1000000 + int(stop["fid"])
        stop_virtual = -stop_pid
        print(
            "[NEAREST_STOP] evaluating candidate: "
            f"fid={stop['fid']}, name={stop['name']!r}, virtual_id={stop_virtual}, "
            f"edge_id={stop['edge_id']}, fraction={stop['fraction']}",
            flush=True,
        )

        cur.execute("""
            SELECT seq, path_seq, node, edge, cost, agg_cost
            FROM pgr_withPoints(
                %s,
                %s,
                %s,
                %s,
                directed := false,
                driving_side := 'b',
                details := true
            )
            ORDER BY path_seq
        """, (EDGES_ALL, points_sql, -1, stop_virtual))
        rows = cur.fetchall()

        if not rows:
            print(
                f"[NEAREST_STOP] candidate fid={stop['fid']}: pgr_withPoints returned no rows",
                flush=True,
            )
            continue

        terminal = rows[-1]
        if terminal["edge"] != -1:
            print(
                f"[NEAREST_STOP] candidate fid={stop['fid']}: unreachable; "
                f"rows={len(rows)}, last_row={dict(terminal)}",
                flush=True,
            )
            continue

        route_cost = float(terminal["agg_cost"])
        path_summary = [
            {"path_seq": r["path_seq"], "node": r["node"], "edge": r["edge"],
             "cost": r["cost"], "agg_cost": r["agg_cost"]}
            for r in rows
        ]
        print(
            f"[NEAREST_STOP] candidate fid={stop['fid']}: reachable, "
            f"rows={len(rows)}, network_cost={route_cost}, path={path_summary}",
            flush=True,
        )

        if best is None or route_cost < best["network_cost"]:
            previous_best = best["fid"] if best is not None else None
            best = {
                "fid": int(stop["fid"]),
                "name": stop["name"],
                "network_cost": route_cost,
                "snap_distance": float(stop["snap_distance"]),
                "edge_id": int(stop["edge_id"]),
                "fraction": float(stop["fraction"]),
                "virtual_id": stop_virtual,
            }
            best_rows = rows
            print(
                f"[NEAREST_STOP] new best: fid={best['fid']} "
                f"(previous_best_fid={previous_best}), network_cost={route_cost}",
                flush=True,
            )
        else:
            print(
                f"[NEAREST_STOP] candidate fid={stop['fid']} not selected: "
                f"network_cost={route_cost} >= best_cost={best['network_cost']} "
                f"(best_fid={best['fid']})",
                flush=True,
            )

    if best is None:
        print("[NEAREST_STOP] no reachable stop candidates", flush=True)
        return {
            "status": "no_route",
            "error": "Не удалось построить маршрут ни до одной остановки",
            "src_edge": int(a_snap["edge_id"]),
            "route": [],
        }

    print(
        f"[NEAREST_STOP] selected stop: fid={best['fid']}, name={best['name']!r}, "
        f"network_cost={best['network_cost']}, edge_id={best['edge_id']}, "
        f"fraction={best['fraction']}, snap_distance={best['snap_distance']}m",
        flush=True,
    )

    # Собираем геометрию маршрута. Для каждого ребра используем фактические
    # доли отрезка между текущим и следующим узлом пути.
    route_out = []
    for i, row in enumerate(best_rows):
        edge_id = int(row["edge"])
        if edge_id == -1:
            continue

        info = edge_info.get(edge_id)
        if not info:
            print(f"[NEAREST_STOP] route geometry: edge_id={edge_id} missing from edge_info", flush=True)
            continue

        current_node = int(row["node"])
        next_node = int(best_rows[i + 1]["node"])

        def node_fraction(node):
            if node < 0:
                if point_edge.get(node) == edge_id:
                    return point_fraction[node]
                return None
            if node == int(info["source"]):
                return 0.0
            if node == int(info["target"]):
                return 1.0
            return None

        from_fraction = node_fraction(current_node)
        to_fraction = node_fraction(next_node)

        # Обычные вершины — концы ребра; виртуальные — точки внутри ребра.
        if from_fraction is None or to_fraction is None:
            print(
                f"[NEAREST_STOP] route geometry skipped: edge_id={edge_id}, "
                f"from_node={current_node}, to_node={next_node}, "
                f"from_fraction={from_fraction}, to_fraction={to_fraction}, "
                f"source={info['source']}, target={info['target']}",
                flush=True,
            )
            continue

        geom = info["geom"]
        if from_fraction <= to_fraction:
            part = f"ST_LineSubstring(%s, %s, %s)"
            cur.execute(
                f"SELECT ST_AsGeoJSON(ST_Transform({part}, 4326))::json AS geojson",
                (geom, from_fraction, to_fraction),
            )
        else:
            part = f"ST_Reverse(ST_LineSubstring(%s, %s, %s))"
            cur.execute(
                f"SELECT ST_AsGeoJSON(ST_Transform({part}, 4326))::json AS geojson",
                (geom, to_fraction, from_fraction),
            )
        geom_row = cur.fetchone()
        geojson = geom_row["geojson"] if geom_row else None
        coords = geojson["coordinates"] if geojson else []

        # Стоимость части ребра пропорциональна пройденной доле его длины.
        # Для текущего графа cost/reverse_cost рассчитываются по длине.
        forward = to_fraction >= from_fraction
        full_cost = float(info["cost"] if forward else info["reverse_cost"])
        part_cost = full_cost * abs(to_fraction - from_fraction)

        route_out.append({
            "edge": edge_id,
            "segment": "nearest_stop",
            "accessible": bool(info["accessible"]),
            "priority": float(info["priority"]),
            "cost": part_cost,
            "coords": coords,
        })
        print(
            f"[NEAREST_STOP] route geometry edge: edge_id={edge_id}, "
            f"nodes={current_node}->{next_node}, fractions={from_fraction}->{to_fraction}, "
            f"part_cost={part_cost}, coordinates={len(coords)}",
            flush=True,
        )

    print(
        f"[NEAREST_STOP] response: selected_fid={best['fid']}, "
        f"network_cost={best['network_cost']}, output_edges={len(route_out)}",
        flush=True,
    )
    return {
        "status": "ok",
        "length": round(float(best["network_cost"]), 2),
        "src_edge": int(a_snap["edge_id"]),
        "stop": {
            "fid": best["fid"],
            "name": best["name"],
            "edge_id": best["edge_id"],
            "fraction": best["fraction"],
            "snap_distance": round(best["snap_distance"], 3),
        },
        "snap_distance_a": round(float(a_snap["snap_distance"]), 3),
        "far_stops": far_stops,
        "route": route_out,
    }


@app.route("/route", methods=["POST"])
def route():
    data = request.get_json(silent=True)
    if not data or "a" not in data:
        return jsonify({
            "status": "bad_request",
            "error": "need {a:{lat,lng}}"
        }), 400

    try:
        a = (float(data["a"]["lat"]), float(data["a"]["lng"]))
    except (KeyError, TypeError, ValueError):
        return jsonify({"status": "bad_request", "error": "bad coords"}), 400

    b = None
    if ROUTE_MODE == "point_to_point":
        if "b" not in data:
            return jsonify({
                "status": "bad_request",
                "error": "point_to_point mode needs {a:{lat,lng}, b:{lat,lng}}"
            }), 400
        try:
            b = (float(data["b"]["lat"]), float(data["b"]["lng"]))
        except (KeyError, TypeError, ValueError):
            return jsonify({"status": "bad_request", "error": "bad coords"}), 400
    elif ROUTE_MODE != "nearest_stop":
        return jsonify({
            "status": "server_config_error",
            "error": f"unknown ROUTE_MODE: {ROUTE_MODE}"
        }), 500

    print(f"[ROUTE] dispatch: mode={ROUTE_MODE}, A={a}", flush=True)
    conn = psycopg2.connect(**DB_CONFIG)
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if ROUTE_MODE == "point_to_point":
                result = route_point_to_point(cur, a, b)
            else:
                result = route_nearest_stop(cur, a)
            return jsonify(result)
    finally:
        conn.close()


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "map.html")


@app.route("/favicon.ico")
def favicon():
    return "", 204


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5009, debug=True)
