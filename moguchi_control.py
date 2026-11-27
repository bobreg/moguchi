import time
import os
from structs import MoguchiData
import copy
from pymodbus.client import ModbusSerialClient
from pymodbus.exceptions import ModbusIOException
from log import Moguchi_log
import threading
from typing import Sequence

SERIAL_PORT = '/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0'
SLAVE_ID = 0x01
TARGET_TEMP = 20       # Целевая температура в комнате
TARGET_WATER_TEMP = 35
HYSTERESIS_LOW = 2.0         # Гистерезис
HYSTERESIS_UP = 1.0
TARGET_FLOW_TEMP = 60     # Температура воды (уставка для котла)
TEMPERATURE_FILE_PATH = '/sys/bus/w1/devices/28-00000021a8d4/w1_slave'
LOG_TIME_PERIOD = 3600  # one hour

ENABLE_WARM_HEATERS = 1 << 0
ENABLE_WARM_WATER   = 1 << 1

BURNER_STATE          = 1 << 0
HEATING_CIRCUIT_STATE = 1 << 1
WATER_CIRCUIT_STATE   = 1 << 2
BOILER_STATE          = 1 << 3


class Moguchi:
    def __init__(self):
        self.m_modbus_lock = threading.Lock()
        self.m_target_temp = TARGET_TEMP
        self.m_water_temp = TARGET_WATER_TEMP
        self.m_flow_setpoint = TARGET_FLOW_TEMP
        self.m_temperature = None
        self.m_work = True
        self.m_temperature_file_path = TEMPERATURE_FILE_PATH
        self.controller = ModbusSerialClient(port=SERIAL_PORT, baudrate=19200, parity='N', stopbits=1, bytesize=8, timeout=1)
        self.last_time = time.monotonic()

        self.m_controller_connect_flag = False
        self.m_boiler_change_state_flag = False
        self.m_heat_house_flag = True
        self.m_burner_last_state = False
        
        self.m_moguchi_data = None
        self.m_log = Moguchi_log()
        self.m_log.msg_info('Moguchi activated!')
        

    def connect_to_controller(self):
        if self.m_controller_connect_flag == False:
            if self.controller.connect():
                self.m_log.msg_info('The controller is alive')
                self.m_controller_connect_flag = True

    def read_temperature(self):
        temperature = None
        if os.path.exists(self.m_temperature_file_path):
            try:
                with open(self.m_temperature_file_path, 'r') as file:
                    r = file.read()
                    splt = r.split('t=')
                    if ('YES' in r) and (len(splt) > 1):
                        temperature = int(splt[1]) / 1000
                    else:
                        self.m_log.msg_warn('Temperature sensor CRC error')
                        return None
            except Exception as e:
                self.m_log.msg_warn(f'Read temperature sensor exception - {e}')
        return temperature


    def read_registers(self, addr: int, r_count: int = 1, dev_id: int = SLAVE_ID) -> Sequence[int] | None:
        try:
            with self.m_modbus_lock:
                rs485_data = self.controller.read_holding_registers(address=addr, count=r_count, device_id=dev_id)
                if not rs485_data.isError():
                    return rs485_data.registers
                self.m_log.msg_warn(f'Registers reading false at reg - {hex(addr)}')
        except Exception as e:
            self.m_log.msg_error(f'Connection lost while reading! - {e}. Reg - {hex(addr)}')

        return None


    def write_register(self, val: int, addr: int, dev_id: int = SLAVE_ID) -> bool:
        try:
            with self.m_modbus_lock:
                wr = self.controller.write_registers(address=addr, values=[val], device_id=dev_id)
                if not wr.isError():
                    return True
                self.m_log.msg_warn(f'Can\'t write register {hex(addr)}, data {val}!')
        except Exception as e:
            self.m_log.msg_error(f'Connection lost while writing! - {e}. Reg - {hex(addr)}')
        
        return False


    def set_water_temp(self, temp: int):
        res = self.write_register(int(temp), 0x0037)
        if not res:
            self.m_log.msg_warn(f"Can't write 0x37 register (DHW setpoint = {temp})!")
            return False
        self.m_water_temp = int(temp)
        self.m_log.msg_info(f"DHW setpoint saved to EEPROM: {self.m_water_temp} C")
        return True


    def set_flow_temp(self, temp: int):
        res = self.write_register((temp * 10), 0x0031)
        if not res:
            self.m_log.msg_warn(f"Can't write 0x31 register (Flow setpoint = {temp})!")
            return False
        self.m_flow_setpoint = temp
        self.m_log.msg_info(f"Flow setpoint saved to EEPROM: {self.m_flow_setpoint} C")
        return True


    def read_boiler_data(self) -> MoguchiData | None:
        m_data = None
        boiler_regs = self.read_registers(0x0010, 16)
        if (boiler_regs == None) or (len(boiler_regs) != 16):
            if self.m_boiler_change_state_flag == False:
                self.m_log.msg_info(f'read_boiler_data error')
                self.m_boiler_change_state_flag = True
            return None

        if (boiler_regs[0] >> 8) & BOILER_STATE:  # the boiler is alive
            m_data = MoguchiData()
            m_data.flow_temperature = boiler_regs[8] / 10.0
            m_data.burner_modulation = boiler_regs[12]
            m_data.burner_state = (boiler_regs[13] & BURNER_STATE) != 0
            m_data.heating_circuit_state = (boiler_regs[13] & HEATING_CIRCUIT_STATE) != 0
            m_data.water_circuit_state = (boiler_regs[13] & WATER_CIRCUIT_STATE) != 0
            
            if self.m_burner_last_state != m_data.burner_state:
                self.m_log.msg_info(f'Burner status changed - {m_data.burner_state}')
                self.m_log.msg_info(f'Flow temperature - {m_data.flow_temperature}')
                self.m_burner_last_state = m_data.burner_state

        if self.m_boiler_change_state_flag == True:
            self.m_log.msg_info('Boiler is alive!')
            self.m_boiler_change_state_flag = False

        return copy.copy(m_data)


    def enable_heat(self, on_flag: bool, water_flag: bool = True) -> bool:
        reg = self.read_registers(0x0039, 1)  # read boiler's circuits register
        if reg == None:
            return False
        
        current_state = reg[0]
        new_state = current_state
        if on_flag:
            new_state |= ENABLE_WARM_HEATERS
        else:
            new_state &= ~(ENABLE_WARM_HEATERS)

        if water_flag:
            new_state |= ENABLE_WARM_WATER
        else:
            new_state &= ~(ENABLE_WARM_WATER)

        if new_state != current_state:
            return self.write_register(new_state, 0x0039)  # enable heating circuits
        return True


    def warm_house(self):
        if self.m_moguchi_data != None and self.m_temperature != None:  # globally check connection  
            if not self.m_moguchi_data.water_circuit_state:             # check using water          
                if (self.m_temperature < (self.m_target_temp - HYSTERESIS_LOW)) and \
                    not self.m_moguchi_data.heating_circuit_state:  # enable heat
                    self.m_log.msg_info('Enable house warming')
                    self.enable_heat(True)
                elif (self.m_temperature > (self.m_target_temp + HYSTERESIS_UP)) and \
                    self.m_moguchi_data.heating_circuit_state:  # disable heat
                    self.m_log.msg_info('Disable house warming')
                    self.enable_heat(False)


    def work(self):
        while self.m_work == True:
            # attempt to establish connection
            if not self.m_controller_connect_flag:
                self.connect_to_controller()
                if not self.m_controller_connect_flag:
                    time.sleep(3)
                    continue
                else:
                    self.enable_heat(False, water_flag=True)
                    time.sleep(1)
                    self.set_flow_temp(self.m_flow_setpoint)
                    time.sleep(1)
                    self.set_water_temp(self.m_water_temp)
            
            # main cycle
            try:
                self.m_temperature = self.read_temperature()
                self.m_moguchi_data = self.read_boiler_data()
                if self.m_heat_house_flag:
                    self.warm_house()

                current_time = time.monotonic()
                if (current_time - self.last_time) > LOG_TIME_PERIOD:
                    self.last_time = current_time
                    self.m_log.msg_info(f'Temperatire in the house - {self.m_temperature}')
            except Exception as e:
                self.m_log.msg_error(f"There is a problem Cap - {e}")
            
            time.sleep(1)

        # stopping the service
        if self.m_controller_connect_flag:
            self.enable_heat(False, water_flag=False)
        self.m_log.msg_info("Work thread stop!")


    def get_data(self):
        contex = {
            'temperature': self.m_temperature,
            'flow_temperature': self.m_moguchi_data.flow_temperature if self.m_moguchi_data != None else None,
            'burner_modulation': self.m_moguchi_data.burner_modulation if self.m_moguchi_data != None else None,
            'burner_state': self.m_moguchi_data.burner_state if self.m_moguchi_data != None else None,
            'controller_connection': self.m_controller_connect_flag,
            'boiler_connection': True if self.m_moguchi_data != None else False,
            'temp_sensor': True if self.m_temperature != None else False,
            'heating_circuit_state': self.m_moguchi_data.heating_circuit_state if self.m_moguchi_data != None else None,
            'water_circuit_state': self.m_moguchi_data.water_circuit_state if self.m_moguchi_data != None else None,
            'target_temperature': self.m_target_temp,
            'heat_house': self.m_heat_house_flag,
            'water_temp': self.m_water_temp,
            'flow_setpoint': self.m_flow_setpoint
                }
        return contex


    def set_target_temperature(self, temp: int):
        if (temp >= 7) and (temp <= 27):
            self.m_target_temp = temp
            self.m_log.msg_info(f'New target temperature = {temp} is set via html')
        else:
            self.m_log.msg_warn(f'Wrong target temperature = {temp}. Must be between 7 and 27.')
            return False
        return True


    def set_home_heating(self, flag: bool):
        self.m_heat_house_flag = flag
        if not self.m_heat_house_flag:
            self.m_warming_house_flag = False
            self.enable_heat(False)
            self.m_log.msg_warn(f'Home warming disactivated!.')
        else:
            self.m_log.msg_info(f'Home warming activated!.')


def main():
    print("You have to run the Django server from manage.py.")

if __name__ == "__main__":
    main()