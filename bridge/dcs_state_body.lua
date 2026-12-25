-- Mission-side body for the ATC state bridge.
--
-- Executed by dcs_state_hook.lua via a_do_script inside net.dostring_in('mission').
-- This runs in the REAL mission scripting environment, where the SSE globals
-- (coalition, Group, coord, net) exist. `req` is injected by the hook and holds
-- the parsed request table. Must return a JSON string (built with net.lua2json).
--
-- This file is read fresh on every request, so edits take effect without
-- restarting DCS. The hook returns an explicit error if this file is missing
-- or invalid. Deploy with: ./scripts/dcs.sh bridge

local BRIDGE_BODY_VERSION = '2026-12-25.1'

local function unit_json(u)
    local p = u:getPosition()
    local lat, lon, alt = coord.LOtoLL(p.p)
    -- Late-activated units remain in coalition.getGroups()/getUnits(), at
    -- their authored spawn point. Report activation when the API provides it
    -- so read-only clients can omit those placeholders. Keep the field absent
    -- on API errors rather than misclassifying the unit as inactive.
    local active_ok, active = pcall(function() return u:isActive() end)
    -- p.x is the unit's forward vector; DCS world is x=north, z=east, y=up.
    local heading = math.deg(math.atan2(p.x.z, p.x.x)) % 360
    -- Ground speed (m/s) from the velocity vector, for the low-and-fast check
    -- and the landing-rollout gate. getPosition() has no velocity field, so
    -- read it from getVelocity() (falls back to 0 if unavailable).
    local v = { x = 0, y = 0, z = 0 }
    local ok, vel = pcall(u.getVelocity, u)
    if ok and vel then v = vel end
    local speed = math.sqrt(v.x * v.x + v.y * v.y + v.z * v.z)
    local result = {
        name = u:getName(),
        type = u:getTypeName(),
        x = p.p.x, y = p.p.y, z = p.p.z,
        lat = lat, lon = lon, alt = alt,
        heading = heading,
        speed = speed,
        player = u:getPlayerName() or "",
    }
    if active_ok and type(active) == 'boolean' then
        result.active = active
    end
    return result
end

local function group_json(g, coa)
    local units = {}
    for _, u in ipairs(g:getUnits() or {}) do
        units[#units + 1] = unit_json(u)
    end
    return {
        name = g:getName(),
        coalition = coa,
        category = g:getCategory(),
        units = units,
    }
end

local function snapshot()
    local out = { groups = {}, airbases = {} }
    for _, coa in ipairs({0, 1, 2}) do
        local ok, groups = pcall(coalition.getGroups, coa)
        if ok and groups then
            for _, g in ipairs(groups) do
                out.groups[#out.groups + 1] = group_json(g, coa)
            end
        end
        local ok2, bases = pcall(coalition.getAirbases, coa)
        if ok2 and bases then
            for _, b in ipairs(bases) do
                local p = b:getPoint()
                local lat, lon, alt = coord.LOtoLL(p)
                out.airbases[#out.airbases + 1] = {
                    name = b:getName(),
                    coalition = coa,
                    x = p.x, y = p.y, z = p.z,
                    lat = lat, lon = lon, alt = alt,
                }
            end
        end
    end
    return out
end

local function envelope(ok, payload)
    if ok then
        return net.lua2json({
            v = 1, id = req.id, ok = true,
            bridge_body_version = BRIDGE_BODY_VERSION,
            result = payload,
        })
    end
    return net.lua2json({
        v = 1, id = req.id, ok = false,
        bridge_body_version = BRIDGE_BODY_VERSION,
        error = payload,
    })
end

-- Player-slot callsigns from the mission definition (env.mission). Each slot
-- has a callsign table {name=..., nr=...}; e.g. name="Colt", nr=1 -> "Colt11".
local function callsigns()
    local out = {}
    local function scan(coa_name, coa)
        if type(coa) ~= 'table' or type(coa.country) ~= 'table' then return end
        for _, country in ipairs(coa.country) do
            for _, cat in ipairs({'plane', 'helicopter'}) do
                local groups = country[cat] and country[cat].group
                if type(groups) == 'table' then
                    for _, g in ipairs(groups) do
                        for _, u in ipairs(g.units or {}) do
                            if u.skill == 'Client' or u.skill == 'Player' then
                                local cs = u.callsign
                                local name, nr = '', ''
                                if type(cs) == 'table' then
                                    name = tostring(cs.name or '')
                                    nr = tostring(cs.nr or '')
                                elseif type(cs) == 'string' then
                                    name = cs
                                end
                                out[#out + 1] = {
                                    name = name,
                                    nr = nr,
                                    full = name .. nr,
                                    type = tostring(u.type or ''),
                                    coalition = coa_name,
                                }
                            end
                        end
                    end
                end
            end
        end
    end
    scan('blue', env.mission.coalition.blue)
    scan('red', env.mission.coalition.red)
    return { callsigns = out }
end

-- DCS automatically loads every .lua file in Scripts/Hooks. This file is also
-- read as source by dcs_state_hook.lua, so do nothing during standalone loading.
if type(req) ~= 'table' then return end

local op = req.op
if op == 'status' then
    return envelope(true, snapshot())
elseif op == 'parking' then
    -- Parking spots for an airbase (by name). DCS exposes no taxi-route names,
    -- but each spot has a terminal index and distance to the runway, which we
    -- use to pick a taxi route per parking area.
    local out = { spots = {} }
    for _, b in ipairs(coalition.getAirbases(2)) do
        if b:getName() == req.airbase then
            local ok, parking = pcall(function() return b:getParking() end)
            if ok and parking then
                for _, p in ipairs(parking) do
                    local lat, lon, alt = coord.LOtoLL(p.vTerminalPos)
                    out.spots[#out.spots + 1] = {
                        term = p.Term_Index,
                        dist_rwy = p.fDistToRW,
                        lat = lat, lon = lon, alt = alt,
                    }
                end
            end
        end
    end
    return envelope(true, out)
elseif op == 'callsigns' then
    return envelope(true, callsigns())
elseif op == 'runways' then
    -- Runway ends for an airbase (by name): each has a name (e.g. "25"), the
    -- threshold position and the runway heading. Used to seed airspace.json.
    local out = { runways = {} }
    for _, b in ipairs(coalition.getAirbases(2)) do
        if b:getName() == req.airbase then
            local ok, rwys = pcall(function() return b:getRunways() end)
            if ok and rwys then
                for _, r in ipairs(rwys) do
                    local lat, lon, alt = coord.LOtoLL(r.position)
                    out.runways[#out.runways + 1] = {
                        name = tostring(r.Name or r.name or ''),
                        lat = lat, lon = lon, alt = alt,
                        course = r.course,
                        length = r.length,
                        width = r.width,
                    }
                end
            end
        end
    end
    return envelope(true, out)
elseif op == 'tower' then
    -- Dispatcher/tower position for an airbase (by name). DCS sometimes returns
    -- a Position3 ({p=vec3}) or a zero vec3 (Caucasus origin / Crimea); only a
    -- real local-coord point is accepted, then airbase centre.
    local function as_point(p)
        if type(p) ~= 'table' then return nil end
        if type(p.p) == 'table' then p = p.p end
        if type(p.x) ~= 'number' or type(p.z) ~= 'number' then return nil end
        if p.x == 0 and p.z == 0 then return nil end
        return p
    end
    for _, coa in ipairs({0, 1, 2}) do
        local okb, bases = pcall(coalition.getAirbases, coa)
        if okb and bases then
            for _, b in ipairs(bases) do
                if b:getName() == req.airbase then
                    local p = nil
                    local ok, disp = pcall(function() return b:getDispatcherTowerPos() end)
                    if ok then p = as_point(disp) end
                    if not p then
                        local ok2, tech = pcall(function() return b:getTechObjectPos() end)
                        if ok2 then p = as_point(tech) end
                    end
                    if not p then p = b:getPoint() end
                    local lat, lon, alt = coord.LOtoLL(p)
                    return envelope(true, { name = b:getName(), lat = lat, lon = lon, alt = alt })
                end
            end
        end
    end
    return envelope(false, 'NO_AIRBASE')
elseif op == 'bullseye' then
    -- Coalition bullseye ("main reference point") as set in the mission editor.
    -- Blue is coalition 2 (the same side the airbases are read from). The pilot
    -- reads bullseye off their HSI, so the trainer must use the *mission's*
    -- point — a made-up one would be unverifiable. Returns NO_BULLSEYE when the
    -- mission has none set (getMainRefPoint then gives the origin).
    local coa = tonumber(req.coalition) or 2
    local ok, p = pcall(coalition.getMainRefPoint, coa)
    if not ok or type(p) ~= 'table' then return envelope(false, 'NO_BULLSEYE') end
    if p.x == 0 and p.z == 0 then return envelope(false, 'NO_BULLSEYE') end
    local lat, lon, alt = coord.LOtoLL(p)
    return envelope(true, { coalition = coa, lat = lat, lon = lon, alt = alt })
elseif op == 'terrain' then
    -- Highest ground (metres) in each of `count` map cells, going east from the
    -- south-west corner. `size` is the cell side in degrees. Every cell is
    -- sampled 8 x 8, about 300 m apart; the limits keep one call short.
    local south, west = tonumber(req.south), tonumber(req.west)
    local size, count = tonumber(req.size), tonumber(req.count)
    if not (south and west and size and count) or size <= 0 or size > 0.05
        or count < 1 or count > 25 then
        return envelope(false, 'INVALID_TERRAIN_REQUEST')
    end
    local heights = {}
    for cell = 0, count - 1 do
        local highest = 0
        for i = 0, 7 do
            for j = 0, 7 do
                local p = coord.LLtoLO(south + size * i / 7,
                                       west + size * (cell + j / 7), 0)
                local h = land.getHeight({ x = p.x, y = p.z })
                if h and h > highest then highest = h end
            end
        end
        heights[#heights + 1] = math.ceil(highest)
    end
    return envelope(true, { heights = heights })
elseif op == 'weather' then
    local w = env.mission.weather or {}
    local wind = w.wind or {}
    local ground = wind.atGround or {}
    local clouds = w.clouds or {}
    local vis = w.visibility or {}
    local season = w.season or {}
    -- Mission time of day in seconds since midnight (for the ATIS letter).
    local mission_time_s = nil
    if timer and timer.getAbsTime then
        mission_time_s = timer.getAbsTime()
    elseif env.mission.start_time then
        mission_time_s = env.mission.start_time
    end
    return envelope(true, {
        qnh_mmhg = w.qnh,
        wind_dir = ground.dir,
        wind_speed_ms = ground.speed,
        wind_dir_2000 = (wind.at2000 or {}).dir,
        wind_speed_2000_ms = (wind.at2000 or {}).speed,
        clouds_base_m = clouds.base,
        clouds_density = clouds.density,
        clouds_preset = clouds.preset,
        visibility_m = vis.distance,
        temperature_c = season.temperature,
        fog = w.enable_fog,
        dust = w.enable_dust,
        mission_time_s = mission_time_s,
    })
elseif op == 'set_route' then
    local g = Group.getByName(req.group_name)
    if not g then return envelope(false, 'NO_GROUP') end
    g:getController():setTask({ id = 'Mission', params = { route = req.route_data } })
    return envelope(true, { moved = req.group_name })
elseif op == 'set_task' then
    local g = Group.getByName(req.group_name)
    if not g then return envelope(false, 'NO_GROUP') end
    g:getController():setTask(req.task_data)
    return envelope(true, { tasked = req.group_name })
elseif op == 'message' then
    local text = tostring(req.text or '')
    if req.mission then
        -- Separate, targeted mission-message destination for the optional
        -- pilot transcript. Keep the existing chat path below unchanged.
        local target = tostring(req.player or '')
        if target == '' or text == '' then
            return envelope(false, 'MISSING_PLAYER_OR_TEXT')
        end
        if not trigger or not trigger.action or not trigger.action.outTextForUnit then
            return envelope(false, 'NO_UNIT_MESSAGE_API')
        end
        for _, coa in ipairs({0, 1, 2}) do
            local ok, groups = pcall(coalition.getGroups, coa)
            if ok and groups then
                for _, group in ipairs(groups) do
                    for _, unit in ipairs(group:getUnits() or {}) do
                        local ok_player, player = pcall(unit.getPlayerName, unit)
                        if ok_player and player == target then
                            local ok_id, unit_id = pcall(unit.getID, unit)
                            if ok_id and unit_id then
                                local ok_send = pcall(
                                    trigger.action.outTextForUnit,
                                    unit_id, text, tonumber(req.duration) or 8, false)
                                if ok_send then
                                    return envelope(true, { sent = 'mission', to = target })
                                end
                            end
                            return envelope(false, 'UNIT_MESSAGE_FAILED')
                        end
                    end
                end
            end
        end
        return envelope(false, 'PLAYER_NOT_FOUND')
    end
    -- Post text to a player's in-game chat/message log (no .miz edit). Used by
    -- the bot's --debug "comms log": it echoes every radio exchange (the pilot's
    -- STT transcript and the ATC reply) back to the asking player, so a trainer
    -- can read what was heard and answered. Targets one player by name when known
    -- (net.send_chat_to), else the whole mission (trigger.action.outText).
    if req.player and req.player ~= '' and net.get_player_list then
        for _, pid in ipairs(net.get_player_list()) do
            local info = net.get_player_info and net.get_player_info(pid) or {}
            if info and info.name == req.player then
                net.send_chat_to(text, pid)
                return envelope(true, { sent = 'player', to = req.player })
            end
        end
    end
    if trigger and trigger.action and trigger.action.outText then
        trigger.action.outText(text, tonumber(req.duration) or 8)
        return envelope(true, { sent = 'all' })
    end
    return envelope(false, 'NO_MESSAGE_API')
else
    return envelope(false, 'UNKNOWN_OP')
end
