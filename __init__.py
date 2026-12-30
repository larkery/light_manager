## TODO
## implement interceptor functions to lock + latch
## add service call to lock / latch
## add service call to unlock / unlatch
## ZIGTIMISE (see BACKGROUND_MIN_GROUP before adding groups)
## Merge in on/off stuff?
## Add transitions? Split commands in interceptor?
import asyncio
import logging
_LOGGER = logging.getLogger(__name__)

from .interceptor import setup_service_call_interceptor

from homeassistant.helpers.target import async_extract_referenced_entity_ids, TargetSelection

import homeassistant.util.dt as dt_util
from homeassistant.helpers.sun import get_astral_observer
from astral import sun as astral_sun

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_BRIGHTNESS_PCT,
    ATTR_BRIGHTNESS_STEP,
    ATTR_BRIGHTNESS_STEP_PCT,
    ATTR_COLOR_NAME,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_TRANSITION,
    ATTR_XY_COLOR,
    ATTR_COLOR_MODE,
    ATTR_FLASH,
    ATTR_EFFECT,
    ATTR_HS_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_RGBWW_COLOR,
    ATTR_WHITE,
    ColorMode,
)

from homeassistant.const import (
    ATTR_ENTITY_ID, SERVICE_TURN_ON, SERVICE_TOGGLE, SERVICE_TURN_OFF, STATE_ON, STATE_OFF
)

from collections import defaultdict
from math import tanh

from homeassistant.core import Context

# block name -> settings
lightsets = {}

# light entity -> stuff
managed_lights = {}
# A group command is flooded: every router rebroadcasts it, about twice
# each. Captures measured ~64 transmissions per group command against ~4
# per unicast (command plus APS ack), so a group only saves airtime when it
# replaces about 15 commands. No group here is that big, so the periodic
# updates (paced, see update) in effect never use one. For commands someone
# asked for, and forced updates, airtime hardly matters; the trade is a
# burst of floods, which can overflow the routers' broadcast tables,
# against unicasts arriving FANOUT_STAGGER apart. A group is used when it
# replaces at least USER_MIN_GROUP commands.
BACKGROUND_MIN_GROUP = 16
USER_MIN_GROUP = 4

# Gap between the extra commands the interceptor sends after the one it
# rewrites. 0: they all go at once, and zigpy queues them at the
# coordinator (it limits the requests in flight itself), which sends one
# frame at a time anyway. It was 50 ms, when the last of a 9-light set
# waited 400 ms.
FANOUT_STAGGER = 0

# Lightset targets move in steps too small to see, and a light counts as
# already there when it is within the tolerance. Bulbs store colour
# temperature in mireds and report brightness slightly off what was sent
# (3640 K comes back as 3649 K, 255 as 253), so without the tolerance an
# exact comparison never matches and every update re-sends to every light.
# Each step must be bigger than its tolerance, or a step would never send.
BRIGHTNESS_STEP = 4
MIRED_STEP = 5
BRIGHTNESS_TOLERANCE = 2
MIRED_TOLERANCE = 2


@service("light.lock")
def lock(lights = [],
         brightness = None,
         temperature = None):
    """yaml
name: Lock lights to temperature
fields:
    lights:
      required: true
      selector:
        entity:
          filter:
            domain: light
          multiple: true
    brightness:
       required: true
       default: 1
       selector:
         number:
           min: 1
           max: 255
    temperature:
       required: true
       default: 2200
       selector:
         number:
           min: 2200
           max: 5000
    """
    global managed_lights
    lights = zha_expand(lights)
    for light in lights:
        if light in managed_lights:
            managed_lights[light]["lock"] = (brightness, temperature)
            managed_lights[light]["latch"] = False
    task.sleep(0.2)
    update(force = True, transition = 2)

@service("light.unlock")
def unlock(lights = []):
    """yaml
name: Unlock managed lights
fields:
    lights:
      required: true
      selector:
        entity:
          filter:
            domain: light
          multiple: true

    """
    global managed_lights
    lights = zha_expand(lights)
    for light in lights:
        if light in managed_lights:
            managed_lights[light]["lock"] = None
            managed_lights[light]["latch"] = False
    update(force = True, transition = 2)

@service("light.manage")
def manage(lightset=None,
           lights=[], # a list of entity IDs
           brightness_min=150.0,
           brightness_max=255.0,
           brightness_k = 25.0,
           brightness_x = 0.0,
           temperature_min = 2210,
           temperature_max = 4000,
           temperature_k = 22.0,
           temperature_x = 0.05):
    """yaml
name: Manage lights
description: Set lights to solar management
fields:
    lightset:
      required: true
      selector:
        text:
    lights:
      required: true
      selector:
        entity:
          filter:
            domain: light
          multiple: true
    brightness_min:
      required: true
      default: 200
      selector:
        number:
          min: 0
          max: 255
          mode: slider
    brightness_max:
      required: true
      default: 255
      selector:
        number:
          min: 0
          max: 255
          mode: slider
    temperature_min:
       required: true
       default: 2500
       selector:
         number:
           min: 2200
           max: 5000
           mode: slider
    temperature_max:
       required: true
       default: 3500
       selector:
         number:
           min: 2200
           max: 5000
           mode: slider
    brightness_k:
       required: true
       default: 25.0
       selector:
         number:
    brightness_x:
       required: true
       default: 0
       selector:
         number:
    temperature_k:
       required: true
       default: 22.0
       selector:
         number:
    temperature_x:
       required: true
       default: 0.05
       selector:
         number:
    """
    global lightsets, managed_lights
    lights = zha_expand(lights)
    unmanage(lights)
    
    # re-manage them
    for light in lights:
        managed_lights[light] = {
            "lightset": lightset, 
            "lock": None, # or (brightness, temperature)
            "latch": False # latch is whether to ignore until next off
        }

    lightsets[lightset] = {
        "brightness":(brightness_k, brightness_x,
                      brightness_min, brightness_max),
        "temperature":(temperature_k, temperature_x,
                       temperature_min, temperature_max),
        "state": None
    }

    update(force = True)

@service("light.unmanage")
def unmanage(lights=[], lightset=None):
    """yaml
name: Stop managing lights
fields:
    lightset:
      selector:
        text:
    lights:
      required: true
      selector:
        entity:
          filter:
            domain: light
          multiple: true
    """
    global lightsets, managed_lights
    lights = zha_expand(lights)
    for light in list(lights) + [k for (k,v) in managed_lights.items()
                                 if v["lightset"] == lightset]:
        managed_lights.pop(light, None)

@time_trigger("cron(*/2 * * * *)")
@service("light.update_managed")
def update(now = None, force = False, transition = 0):
    global lightsets, managed_lights, context
    
    times = get_times(hass)
    if now:
        times = list(times)
        times[0] = now
        times = tuple(times)
    set_states = {name:quantise(curve(times, parameters["brightness"]),
                                curve(times, parameters["temperature"]))
                  for (name, parameters) in lightsets.items()}

    changed = False
    for name in set_states:
        if lightsets[name]["state"] != set_states[name]:
            lightsets[name]["state"] = set_states[name]
            changed = True

    if not(changed or force):
        log.debug("No change to the expected states - early exit")
        return
    
    current_states = {}
    for id in state.names(domain = 'light'):
        val = state.get(id)
        if val == 'unavailable': continue
        att = state.getattr(id)
        if val == 'off' and managed_lights.get(id, {}).get("latch", False):
            managed_lights[id]["latch"] = False
        
        current_states[id] = (att.get(ATTR_BRIGHTNESS, None),
                              att.get(ATTR_COLOR_TEMP_KELVIN, None))
        
    # brightness and temperature should either be whatever
    # is in lock, or whatever the lightset says, or OFF
    # if the light is off. Next we want to reconcile these
    # and then issue the minimal set of zigbee commands
    target_states = {}
    for name, ml in managed_lights.items():
        if ml["latch"] or not(current_states.get(name, (None, None))[0]):
            continue # we don't interfere while latched, or turn on what's off
        elif ml["lock"]:
            target_states[name] = ml["lock"] # we respect the lock state
        else:
            target_states[name] = set_states[ml["lightset"]] # or the set state

    actions = reconcile(current_states, target_states,
                        min_group = USER_MIN_GROUP if force else BACKGROUND_MIN_GROUP)

    log.debug(f"AIM FOR {target_states} execute {actions}")

    for (entity, (brightness, temperature)) in actions.items():
        # current_states is a snapshot, and these sends are paced, so a light
        # may have been turned off since; a brightness command would turn it
        # back on. Look again just before sending.
        if brightness and not any_on(entity):
            continue
        # can I use context here??
        if brightness:
            turn_on({
                ATTR_ENTITY_ID: entity,
                ATTR_COLOR_TEMP_KELVIN: temperature,
                ATTR_BRIGHTNESS: brightness,
                ATTR_TRANSITION: transition
            })
        else:
            hass.services.async_call(
                "light", SERVICE_TURN_OFF,
                {ATTR_ENTITY_ID:entity},
                context=context
            )
        task.sleep(0.4)

@pyscript_compile
def any_on(entity):
    """Is the light, or any member if it's a ZHA group, on right now?"""
    for e in zha_expand([entity]):
        s = hass.states.get(e)
        if s and s.state == STATE_ON:
            return True
    return False

@pyscript_compile
def reconcile(current_states, target_states, min_group = USER_MIN_GROUP):
    (g2l, l2g) = zha_group_map()
    actions = {}
    action_entity = {}

    for (entity, tgt) in sorted(target_states.items(),
                                key = lambda x : -len(g2l.get(x[0], []))):
        for entity in g2l.get(entity, [entity]):
            if not same_state(current_states.get(entity, None), tgt):
                actions[entity] = tgt
                action_entity[entity] = entity
            elif entity in actions:
                del actions[entity]
                del action_entity[entity]

    target_states = actions
    if len(actions) > 1: ## only optimise if there are multiple changes to execute
        ## expand out all the groups we could use
        relevant_groups = set([])
        for entity in actions.keys():
            relevant_groups.update(l2g[entity])

        ## for each group we could use, can we use it to get to target?
        relevant_groups = list(sorted(relevant_groups, key= lambda g:len(g2l[g])))
        for g in relevant_groups:
            ls = g2l.get(g, set())
            states = [target_states.get(l, current_states.get(l, None)) for l in ls]
            # aim for a target if one is pending, as members within
            # tolerance of it count as matching
            aim = next((target_states[l] for l in ls if l in target_states),
                       states[0] if states else None)
            if states and all(same_state(s, aim) for s in states): # can use group
                # is it better to use it or not?
                # this is how many distinct actions we already have for these lights
                cur = len(set([action_entity[l] for l in ls if l in action_entity]))
                if cur >= min_group:
                    for l in ls:
                        action_entity[l] = g
                        actions[g] = aim
        actions_2 = {}
        for e,a in actions.items():
            if e in action_entity:
                actions_2[action_entity[e]] = a
        actions = actions_2

    return actions

@pyscript_compile
def quantise(brightness, kelvin):
    brightness = min(255, max(1, BRIGHTNESS_STEP * round(brightness / BRIGHTNESS_STEP)))
    mired = MIRED_STEP * round(1000000 / kelvin / MIRED_STEP)
    return (brightness, round(1000000 / mired))

@pyscript_compile
def same_state(a, b):
    """Equal, or (brightness, kelvin) pairs that look the same."""
    if not (isinstance(a, tuple) and isinstance(b, tuple)):
        return a == b
    (ab, ak), (bb, bk) = a, b
    if ab is None or bb is None:
        if ab != bb: return False
    elif abs(ab - bb) > BRIGHTNESS_TOLERANCE:
        return False
    if ak is None or bk is None:
        return ak == bk
    return abs(1000000 / ak - 1000000 / bk) <= MIRED_TOLERANCE

def curve(times, params):
    now, sunrise, noon, sunset = times
    (k, x, minimum, maximum) = params
    if now < noon:
        x = (1+tanh(k*(now - (sunrise + x))))/2
    else:
        x = (1+tanh(k*(sunset - (now + x))))/2
    return int(minimum + (maximum - minimum) * x)

def get_times(hass):
    tz = dt_util.get_default_time_zone()
    now = dt_util.now()                 # local time, not UTC
    observer = get_astral_observer(hass)
    today = now.date()

    sunrise = astral_sun.sunrise(observer, today, tzinfo=tz)
    sunset = astral_sun.sunset(observer, today, tzinfo=tz)
    noon = astral_sun.noon(observer, today, tzinfo=tz)

    def frac(t):
        return (t.hour + t.minute / 60) / 24

    return (frac(now), frac(sunrise), frac(noon), frac(sunset))

##################### poking about in zha ##########

@pyscript_compile
def zha_expand(entities):
    g2l, l2g = zha_group_map()
    out = set()
    for e in entities:
        if len(g2l[e]): out.update(g2l[e])
        else: out.add(e)
    return out

@pyscript_compile
def zha_group_members(ref, domain):
    members = ref.entity_data.group_proxy.group_info["members"]
    return [entity["entity_id"]
            for member in members
            for entity in member.get("device",{}).get("entities",[])
            if entity["entity_id"].startswith(domain)]

# The map is cached: building it walks every ZHA entity and builds each
# group's group_info, ~70 ms on the event loop, which held up every
# intercepted call (twice: zha_expand and reconcile). It's rebuilt each
# minute (refresh_zha_group_map), so group membership changes show within
# a minute. Not at startup: ZHA's groups may not be there yet, and a map
# without them sent every group as one multicast until the next refresh.
zha_group_maps = None

@pyscript_compile
def zha_group_map():
    global zha_group_maps
    if zha_group_maps is None:
        zha_group_maps = build_zha_group_map()
    # Copies: callers index these defaultdicts, which inserts empty sets
    # (zha_expand's g2l[e] for a plain light), and an empty set in the
    # shared map made reconcile skip that light from then on.
    g2l, l2g = zha_group_maps
    return (defaultdict(set, g2l), defaultdict(set, l2g))

@time_trigger("cron(* * * * *)")
def refresh_zha_group_map():
    global zha_group_maps
    zha_group_maps = build_zha_group_map()

@pyscript_compile
def build_zha_group_map():
    g2l = defaultdict(set)
    l2g = defaultdict(set)
    for refs in hass.data['zha'].gateway_proxy.ha_entity_refs.values():
        for ref in refs:
            entity_id = ref.ha_entity_id
            if ref.entity_data.group_proxy:
                members = zha_group_members(ref, 'light.')
                g2l[entity_id].update(members)
                for m in members: l2g[m].add(entity_id)
    # if a group is fully within another group, l2g[sub] -> super
    for g,ls in g2l.items():
        other_groups = [g2 for l in ls
                        for g2 in l2g[l]
                        if g2l[g2] > ls]
        for g2 in other_groups:
            l2g[g].add(g2)
    return (g2l, l2g)

########### intercepting off/on/toggle ################

context = Context()

@pyscript_compile
def has_transition(data):
    return data.get(ATTR_TRANSITION, 0) > 0

@pyscript_compile
def needs_split(data):
    return has_transition(data) \
        and ATTR_BRIGHTNESS in data \
        and ATTR_COLOR_TEMP_KELVIN in data

@pyscript_compile
async def expand_target(data):
    selected = async_extract_referenced_entity_ids(
        hass,
        TargetSelection(data)
    )

    data.pop('area_id', None)
    data.pop('device_ids', None)
    data.pop('floor_ids', None)
    data.pop('label_ids', None)

    data[ATTR_ENTITY_ID] = list(filter(lambda x : x.startswith('light.'),
                                       selected.referenced | selected.indirectly_referenced))

@pyscript_compile
async def intercept(call, data):
    global context
    # skip our own calls
    if call.context == context: return
    
    await expand_target(data)
    
    if call.service == SERVICE_TURN_ON:
        await intercept_on(data, zha_expand(data.get(ATTR_ENTITY_ID, [])))
    elif call.service == SERVICE_TURN_OFF:
        latch_off(zha_expand(data.get(ATTR_ENTITY_ID)))

        ## optimise turn off messages
        target_state = {id: False for id in data.get(ATTR_ENTITY_ID)}
        all_states = hass.states.async_all()
        current_state = {entity.entity_id: entity.state == STATE_ON
                         for entity in all_states
                         if entity.entity_id.startswith('light.')}
        actions = reconcile(current_state, target_state)
        data[ATTR_ENTITY_ID] = list(actions.keys())
    elif call.service == SERVICE_TOGGLE:
        entities = data.get(ATTR_ENTITY_ID)
        offs,ons = [],[]

        current_state = {}
        target_state = {}
        # this won't necessarily work quite right
        # as we might not have members of every group
        for e in entities:
            s = hass.states.get(e)
            if s:
                if s.state == STATE_ON:
                    current_state[e] = True
                    target_state[e] = False
                elif s.state == STATE_OFF:
                    current_state[e] = False
                    target_state[e] = True
        
        actions = reconcile(current_state, target_state)
        for (e, a) in actions.items():
            if a: ons.append(e)
            else: offs.append(e)
        data[ATTR_ENTITY_ID] = offs
        latch_off(offs)
        if len(ons):
            # hopefully we will intercept this again in a minute
            # and add in the desired brightness
            await hass.services.async_call(
                "light", SERVICE_TURN_ON, {ATTR_ENTITY_ID: ons}
            )
        
@pyscript_compile
async def intercept_on(data, expanded_entities):
    global lightsets, managed_lights, context
    # does it affect our entities?
    params = data["params"]
    latches =  ATTR_BRIGHTNESS in params \
        or ATTR_BRIGHTNESS_PCT in params \
        or ATTR_BRIGHTNESS_STEP_PCT in params \
        or ATTR_BRIGHTNESS_STEP in params \
        or ATTR_COLOR_TEMP_KELVIN in params \
        or ATTR_RGB_COLOR in params \
        or ATTR_HS_COLOR in params \
        or ATTR_RGBW_COLOR in params \
        or ATTR_RGBWW_COLOR in params \
        or ATTR_XY_COLOR in params \
        or ATTR_WHITE in params \
        or ATTR_COLOR_NAME in params
    if latches:
        # TODO could zigtimise here
        for entity in expanded_entities:
            if entity in managed_lights:
                _LOGGER.debug(f"LATCH ON {entity}")
                managed_lights[entity]["latch"] = True

        if needs_split(params):
            # we are running within the interceptor, so whatever
            # we leave alone will happen first; that will be transition brightness
            temp = params[ATTR_COLOR_TEMP_KELVIN]
            del params[ATTR_COLOR_TEMP_KELVIN]
            params[ATTR_TRANSITION] = params[ATTR_TRANSITION] / 2
            # later we want to do the next thing
            turn_on(
                {ATTR_ENTITY_ID: data[ATTR_ENTITY_ID],
                 ATTR_COLOR_TEMP_KELVIN: temp,
                 ATTR_TRANSITION: params[ATTR_TRANSITION]},
                params[ATTR_TRANSITION]+0.1
            )
    else:
        # early abort
        for entity in expanded_entities:
            if entity in managed_lights: break
        else: return

        target_state = {}
        current_state = {}
        for entity in expanded_entities:
            st = managed_lights.get(entity, {"latch":False, "lock":None, "lightset":None})
            ls = lightsets.get(st["lightset"], {"state":True}).get("state")
            if st["latch"]:
                target_state[entity] = True
            elif st["lock"]:
                target_state[entity] = st["lock"]
            else:
                target_state[entity] = ls
            cur_st = hass.states.get(entity)
            if cur_st and cur_st.state == STATE_ON:
                if target_state[entity] == True:
                    current_state[entity] = True
                else:
                    current_state[entity] = (cur_st.attributes.get(ATTR_BRIGHTNESS),
                                             cur_st.attributes.get(ATTR_COLOR_TEMP_KELVIN))
            else:
                current_state[entity] = False
        actions = reconcile(current_state, target_state)
        actions = list(actions.items())
        if actions:
            (entity, action) = actions[0]
            data[ATTR_ENTITY_ID] = [entity]
            # body own action
            if type(action) is tuple:
                params[ATTR_BRIGHTNESS] = action[0]
                params[ATTR_COLOR_TEMP_KELVIN] = action[1]
            if needs_split(params):
                temp = params[ATTR_COLOR_TEMP_KELVIN]
                params[ATTR_TRANSITION] = params[ATTR_TRANSITION] / 2
                del params[ATTR_COLOR_TEMP_KELVIN]
                # later we want to do the next thing
                turn_on(
                    {ATTR_ENTITY_ID: [entity],
                     ATTR_COLOR_TEMP_KELVIN: temp,
                     ATTR_TRANSITION: params[ATTR_TRANSITION]},
                    params[ATTR_TRANSITION]+0.1
                )
            # extra actions:
            for (i, (entity, action)) in enumerate(actions[1:]):
                call_data = params | {ATTR_ENTITY_ID: [entity]}
                if type(action) is tuple:
                    call_data = call_data | {
                        ATTR_BRIGHTNESS: action[0],
                        ATTR_COLOR_TEMP_KELVIN: action[1]
                    }
                turn_on(call_data, delay = (i + 1) * FANOUT_STAGGER)
                
@pyscript_compile
def turn_on(data, delay = 0):
    hass.async_create_task(_turn_on(data, delay = delay))    

@pyscript_compile
async def _turn_on(data, delay = 0):
    if delay:
        await asyncio.sleep(delay)
    if needs_split(data):
        _LOGGER.debug(f"Split turn on {data}")
        temp = data[ATTR_COLOR_TEMP_KELVIN]
        del data[ATTR_COLOR_TEMP_KELVIN]
        await hass.services.async_call(
            "light", SERVICE_TURN_ON, data, context = context
        )
        await asyncio.sleep(data[ATTR_TRANSITION]+0.1)
        del data[ATTR_BRIGHTNESS]
        data[ATTR_COLOR_TEMP_KELVIN] = temp
        await hass.services.async_call(
            "light", SERVICE_TURN_ON, data, context = context
        )
    else:
        _LOGGER.debug(f"Plain turn on {data}")
        await hass.services.async_call(
            "light", SERVICE_TURN_ON, data, context = context
        )

@pyscript_compile
def latch_off(entities):
    global managed_lights
    for e in entities:
        if managed_lights.get(e, {}).get("latch", False):
            managed_lights[e]["latch"] = False

interceptors = []

@time_trigger('startup')
def init():
    global interceptors
    interceptors.extend([
        setup_service_call_interceptor( hass, 'light', SERVICE_TURN_ON, intercept ),
        setup_service_call_interceptor( hass, 'light', SERVICE_TURN_OFF, intercept ),
        setup_service_call_interceptor( hass, 'light', SERVICE_TOGGLE, intercept )
    ])
    event.fire('light_manager_ready')

@time_trigger('shutdown')
def cleanup():
    global interceptors
    for i in interceptors: i()
    interceptors = []


BRIGHTNESS_FROM_OFF = 25

@service('light.change_brightness')
def change(lights = [], delta_brightness = 0):
    """yaml
name: Change brightness
fields:
    lights:
        required: true
        selector:
            entity:
                filter:
                    domain: light
                multiple: true
    delta_brightness:
        required: true
        default: 5
        selector:
          number:
            min: -100
            max: 100
    """

    try:
        br = None
        current_state = {}
        target_state = {}
        for e in zha_expand(lights):
            if state.get(e) != 'on':
                continue
            cur = state.getattr(e).get(ATTR_BRIGHTNESS)
            if cur is None:
                continue # on/off only light
            cur = float(cur)
            current_state[e] = cur
            if br is None:
                br = cur
            elif delta_brightness < 0:
                br = min(br, cur)
            else:
                br = max(br, cur)

        if br is None:
            # nothing on: brightening turns the lights on dim
            # (explicit brightness, so it latches)
            if delta_brightness > 0:
                light.turn_on(entity_id = lights, brightness = BRIGHTNESS_FROM_OFF)
            return

        t = min(255, max(1, int(br + float(delta_brightness))))
        for e in current_state:
            target_state[e] = t
        actions = reconcile(current_state, target_state)
        if len(actions):
            light.turn_on(entity_id = list(actions.keys()),
                          brightness = t)
    except Exception as e:
        log.error(f"change_brightness {lights} {delta_brightness}: {e}")

# light.toggle flips each target on its own, so a mix of on and off lights
# stays a mix. This treats the targets as one: if any is on, they all go
# off, otherwise they all come on. A ZHA group already reads 'on' when any
# member is, so groups need no looking inside. The turn_on/turn_off go
# through the interceptor, so managed lights get their usual brightness.
# (pyscript can't run generator expressions, hence the list.)
@service('light.toggle_together')
def toggle_together(lights = [], transition = None):
    """yaml
name: Toggle lights together
description: Turn all the lights off if any of them is on, otherwise turn them all on.
fields:
    lights:
        required: true
        selector:
            entity:
                filter:
                    domain: light
                multiple: true
    transition:
        required: false
        selector:
            number:
                min: 0
                max: 300
                step: 0.1
                unit_of_measurement: seconds
    """
    if isinstance(lights, str):
        lights = [lights]
    data = {ATTR_ENTITY_ID: list(lights)}
    if transition is not None:
        data[ATTR_TRANSITION] = transition
    if any([state.get(e) == STATE_ON for e in lights]):
        light.turn_off(**data)
    else:
        light.turn_on(**data)
