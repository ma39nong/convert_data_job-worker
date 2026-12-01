"""Frozen canonical58 names; no robot runtime dependency."""
SHARPA_JOINT_NAMES = (
    "thumb_CMC_FE",
    "thumb_CMC_AA",
    "thumb_MCP_FE",
    "thumb_MCP_AA",
    "thumb_IP",
    "index_MCP_FE",
    "index_MCP_AA",
    "index_PIP",
    "index_DIP",
    "middle_MCP_FE",
    "middle_MCP_AA",
    "middle_PIP",
    "middle_DIP",
    "ring_MCP_FE",
    "ring_MCP_AA",
    "ring_PIP",
    "ring_DIP",
    "pinky_CMC",
    "pinky_MCP_FE",
    "pinky_MCP_AA",
    "pinky_PIP",
    "pinky_DIP",
)

GROUPS = {
    'left_arm': ('fr3_left', tuple(f'left_fr3_joint{i}' for i in range(1,8))),
    'left_hand': ('sharpa_left', tuple(f'left_{n}' for n in SHARPA_JOINT_NAMES)),
    'right_arm': ('fr3_right', tuple(f'right_fr3_joint{i}' for i in range(1,8))),
    'right_hand': ('sharpa_right', tuple(f'right_{n}' for n in SHARPA_JOINT_NAMES)),
}
FR3_POLICY_TO_COMMAND={f'{side}_fr3_joint{i}':f'{side}_fr3v2_joint{i}' for side in ('left','right') for i in range(1,8)}

def output_topic(group):
    return f'/devices/{GROUPS[group][0]}/action/command'

LEFT_SHARPA_NAMES=tuple("left_"+n for n in SHARPA_JOINT_NAMES)
