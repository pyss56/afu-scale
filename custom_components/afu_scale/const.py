"""AFU 体脂秤集成常量"""

DOMAIN = "afu_scale"

CONF_HEIGHT_CM = "height_cm"
CONF_SEX = "sex"
CONF_AGE = "age"

DEFAULT_HEIGHT_CM = 175
DEFAULT_SEX = "male"
DEFAULT_AGE = 29

# GATT 服务 / 特征
SERVICE_UUID = "0000ffb0-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR_UUID = "0000ffb2-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "0000ffb1-0000-1000-8000-00805f9b34fb"

# 报文魔数 / 稳定标志
# 实测：data[2] bit7=1 才是锁定后的稳定帧（data[6]==0x02 只是模式字节，一直存在）
PACKET_MAGIC = 0xAC
STABLE_FLAG = 0x80
MEASURE_MODE = 0x02

# 握手包（某些固件需要写入后才推送完整数据）
HANDSHAKE = bytes([0xFD, 0x37, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x37])

# 连接参数
CONNECT_TIMEOUT = 30
CONNECT_ATTEMPTS = 3
RECONNECT_DELAY = 30

# 多用户档案
CONF_PROFILES = "profiles"
AUTO_USER_LABEL = "自动识别"
UNKNOWN_USER_LABEL = "未识别"
# 自动匹配体重容差（kg）：测量体重与档案参考体重之差在该范围内才算候选
AUTO_MATCH_TOLERANCE_KG = 8.0
