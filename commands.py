"""
Firmware command catalog — the single source of truth for every control UI.

Both the local page on this Pi and the PC Motion Control Center draw their buttons from
GET /api/commands, so a firmware change only needs an edit here.

Each Pi drives one cart, and each kind of cart runs its own firmware: CART in the Pi's .env
(Ansible writes it from the `cart` host variable) picks the catalog. The front and rear
ceiling carts run the same firmware (it reads which one it is from EEPROM: ERC), and so do
the front and rear table carts.

  group     one mechanism: buttons (`actions`), plus optional number inputs:
              move     absolute move, sent as "<prefix>,<value>" (also what "Home & park" uses)
              move_by  relative move, sent as "<prefix>,<delta>"
            `min` / `max` on a move are the limits the firmware documents.

`timeout` (seconds) is how long the Pi waits for OK/ERROR. None means "use the Pi's
COMMAND_TIMEOUT": calibrate / home / move can take well over 30 s on the real rig at
low speed, so they follow the one configurable default instead of a guessed number.

Not offered as buttons on purpose: EWC (rewrites the cart type in EEPROM). It can still be
sent from the custom-command box when really needed.
"""

QUERY_TIMEOUT = 10      # position / cart-type queries answer at once


def _query(cmd, label='Position'):
    return {'cmd': cmd, 'label': label, 'timeout': QUERY_TIMEOUT}


def rail(axis):
    """A linear slider (X / Y / Z): homes to 0, then moves in mm from there."""
    return {
        'title': f'{axis} Axis', 'range': 'mm from home',
        'actions': [{'cmd': f'S{axis}C', 'label': 'Calibrate'}, {'cmd': f'S{axis}H', 'label': 'Home'},
                    _query(f'S{axis}P')],
        'move': {'prefix': f'S{axis}MA', 'label': 'Move to', 'unit': 'mm'},
        'move_by': {'prefix': f'S{axis}MR', 'label': 'Move by', 'unit': 'mm'},
    }


def rotation(calibrate):
    """Turntable: -180 … 180 degrees, 0 = facing the front of the room."""
    actions = [{'cmd': 'RC', 'label': 'Calibrate'}] if calibrate else []
    return {
        'title': 'Rotation', 'range': '-180° – 180°',
        'actions': actions + [{'cmd': 'RH', 'label': 'Home'}, _query('RP', 'Angle')],
        'move': {'prefix': 'RM', 'label': 'Rotate to', 'unit': '°', 'min': -180, 'max': 180},
    }


CART_TYPE = {
    'title': 'Cart', 'range': 'front or rear (EEPROM)',
    'actions': [_query('ERC', 'Front or rear?')],
}

ELEVATOR = {
    'title': 'Elevator', 'range': '82 – 182 cm',
    'actions': [_query('EGP')],
    'move': {'prefix': 'ESP', 'label': 'Move to', 'unit': 'cm', 'min': 82, 'max': 182},
}

CAMERA_SLIDER = {
    'title': 'Camera Slider', 'range': 'left or right cameras centered',
    'actions': [{'cmd': 'SXC', 'label': 'Calibrate'}, {'cmd': 'SXH', 'label': 'Home'},
                {'cmd': 'SXML', 'label': 'Left cameras to center'},
                {'cmd': 'SXMR', 'label': 'Right cameras to center'},
                _query('SXP')],
}

DIXIE_ROTATION = {
    'title': 'Rotation', 'range': 'camera on top or bottom',
    'actions': [{'cmd': 'RC', 'label': 'Calibrate'}, {'cmd': 'RH', 'label': 'Home'},
                {'cmd': 'RT', 'label': 'Camera to top'}, {'cmd': 'RB', 'label': 'Camera to bottom'},
                _query('RP', 'Top or bottom?')],
}

TABLE = {
    'title': 'Table', 'range': 'open 725 – 775 mm, or folded',
    'actions': [{'cmd': 'TC', 'label': 'Calibrate'}, {'cmd': 'TH', 'label': 'Home'},
                {'cmd': 'TF', 'label': 'Fold'}, _query('TP')],
    'move': {'prefix': 'TO', 'label': 'Open to', 'unit': 'mm', 'min': 725, 'max': 775},
}

# `home_sequence`: what "Home all devices" on the PC runs, one after another, on this cart.
CARTS = {
    'camera-lift': {
        'label': 'Camera lift cart',
        'groups': [ELEVATOR, CAMERA_SLIDER],
        'home_sequence': ['SXH'],                       # the elevator has nothing to home
    },
    'ceiling': {
        'label': 'Ceiling cart',
        'groups': [rail('X'), rail('Y'), rail('Z'), rotation(calibrate=False), CART_TYPE],
        'home_sequence': ['SXH', 'SYH', 'SZH', 'RH'],
    },
    'dixie': {
        'label': 'Dixie cart',
        'groups': [DIXIE_ROTATION, rail('Y')],
        'home_sequence': ['RH', 'SYH'],
    },
    'hat': {
        'label': 'HAT cart',
        'groups': [rail('X'), rail('Y'), rail('Z'), rotation(calibrate=True)],
        'home_sequence': ['SXH', 'SYH', 'SZH', 'RH'],
    },
    'table': {
        'label': 'Table cart',
        'groups': [TABLE, rail('Y'), CART_TYPE],
        'home_sequence': ['TH', 'SYH'],
    },
}

MOVE_KINDS = ('move', 'move_by')


def catalog(cart, default_timeout):
    """The cart's groups with every timeout filled in, so clients never have to guess one."""
    def resolve(entry):
        return {**entry, 'timeout': entry.get('timeout') or default_timeout}

    spec = CARTS[cart]
    groups = []
    for group in spec['groups']:
        resolved = {**group, 'actions': [resolve(a) for a in group['actions']]}
        for kind in MOVE_KINDS:
            if kind in group:
                resolved[kind] = resolve(group[kind])
        groups.append(resolved)
    return {'cart': cart, 'cart_label': spec['label'], 'groups': groups,
            'home_sequence': spec['home_sequence'], 'default_timeout': default_timeout}
