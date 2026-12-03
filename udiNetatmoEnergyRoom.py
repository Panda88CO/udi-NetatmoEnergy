#!/usr/bin/env python3

"""
Polyglot v3 node server
Copyright (C) 2023 Universal Devices

MIT License
"""

import time
import threading


try:
    import udi_interface
    logging = udi_interface.LOGGER
    Custom = udi_interface.Custom
except ImportError:
    import logging
    logging.basicConfig(level=logging.DEBUG)


from udiNetatmoEnergyValve import udiNetatmoEnergyValve

#from udi_interface import logging, Custom, Interface
#id = 'main_netatmo'



class udiNetatmoEnergyRoom(udi_interface.Node):
    from udiNetatmoLib import bool2ISY, t_mode2ISY, update_ISY_data,  node_queue, wait_for_node_done, prepare_node_adr, con_state2ISY, convert_temp_unit, ISY2sp_mode, ISY2op_mode, apply_profile_driver_names
    def __init__(self, polyglot, primary, address, name, myNetatmo, home, room_id):
        super().__init__(polyglot, primary, address, name)

        self.poly = polyglot
        self.myNetatmo = myNetatmo
        self._home = home
        self.home_id = home['id']
        self.room_id = room_id
        self.node_ready = False
        self._start_lock = threading.Lock()
        self._started = False
        self.n_queue = []
        #self.module = {'module_id':module_info['main_module'], 'type':'MAIN', 'home_id':module_info['home'] }
        #logging.debug('self.module = {}'.format(self.module))
        self.id = 'ROOM'
        temp_uom = 17 if self.convert_temp_unit(self.myNetatmo.temp_unit) == 1 else 4
        self.drivers = [
            {'driver' : 'CLITEMP', 'value': 0,   'uom': temp_uom, 'name': 'Temperature'},
            {'driver' : 'CLISPH', 'value': 0,   'uom': temp_uom, 'name': 'Set Point'},
            {'driver' : 'CLIMD', 'value': 99,  'uom': 25,       'name': 'Mode'},
            {'driver' : 'GV0', 'value': 0,     'uom': 0,        'name': 'Energy Request'},
            {'driver' : 'GV1', 'value': 0,     'uom': 2,        'name': 'Window Open'},
            {'driver' : 'GV2', 'value': 0,     'uom': 2,        'name': 'Predictive'},
            {'driver' : 'GV3', 'value': 0,     'uom': 151,      'name': 'Last Update Time'},
            {'driver' : 'ST', 'value': 99,     'uom': 25,       'name': 'Room State'},
            ]
        self.apply_profile_driver_names()
        self.primary = primary
        self.address = address
        self.name = name
        self.node = self

        #self.myNetatmo = NetatmoWeather
        #self.home_id = module_info['home']
        #self.main_module_id = module_info['main_module']

        self.poly.subscribe(self.poly.START, self.start, address)
        #self.poly.subscribe(self.poly.STOP, self.stop)
        self.poly.subscribe(self.poly.ADDNODEDONE, self.node_queue)

        self.poly.addNode(self)
        self.wait_for_node_done()
        self.node = self.poly.getNode(address) or self
        logging.info('Start {} room Node'.format(self.name))  
        self.start()

       

    


    def start(self):
        with self._start_lock:
            if self._started:
                return
            self._started = True
            logging.debug('Executing udiNetatmoEnergyRoom start')
            self.addNodes()
            self.updateISYdrivers()
            self.node_ready = True

    def stop (self):
        pass

    def setOffline(self):
        if self.node is not None:
            self.node.setDriver('ST', 0)
    
    def addNodes(self):
        '''addNodes'''

        logging.debug('Adding valves to {} {}'.format(self.name, self._home))

        if 'modules' in self._home:
            for indx in range(0, len(self._home['modules'])):
                valve_info = self._home['modules'][indx]
                logging.debug('Valve check {} {}'.format( self.room_id, valve_info))
                if valve_info.get('room_id') == self.room_id and valve_info.get('type') in ('NRV', 'NATherm1', 'OTM', 'BNS'):
                    valve_name = valve_info.get('name', valve_info['id'])
                    node_name = self.poly.getValidName(valve_name)
                    valve_id = valve_info['id']
                    node_address = self.poly.getValidAddress(self.prepare_node_adr(valve_id, 14))
                    logging.debug('adding valve node : {} {} {} {} {} {}'.format( self.primary, node_address, node_name, self.myNetatmo, self._home,  valve_id))

                    tmp_room = udiNetatmoEnergyValve(self.poly, self.primary, node_address, node_name, self.myNetatmo, self._home,  valve_id)
                    while not tmp_room.node_ready:
                        logging.debug( 'Waiting for node {}-{} to be ready'.format(valve_id, node_name))
                        time.sleep(4)



                
    def update(self, command = None):
        logging.debug('update room data {}'.format(self._home))
        self.myNetatmo.get_home_status(self._home['id'])
        #self.myNetatmo.update_weather_info_instant(self.module['home_id'])
        self.update_ISY_data()

   
        
    def _sync_temp_driver_uom(self, temp_uom: int) -> None:
        for drv in self.drivers:
            if isinstance(drv, dict) and drv.get('driver') in ('CLITEMP', 'CLISPH'):
                drv['uom'] = temp_uom

    def updateISYdrivers(self):
        logging.debug('updateISYdrivers')
        if self.node is not None:
            if self.myNetatmo.get_room_online(self.home_id, self.room_id):
                self.node.setDriver('ST', 1)
                valid_data = False
                is_fahrenheit = self.convert_temp_unit(self.myNetatmo.temp_unit) == 1
                temp_uom = 17 if is_fahrenheit else 4
                self._sync_temp_driver_uom(temp_uom)
                logging.debug('TempUnit = {} ({})'.format(self.myNetatmo.temp_unit, temp_uom))
                room_temp = self.myNetatmo.get_room_temp(self.home_id, self.room_id)
                sp_temp = self.myNetatmo.get_room_setpoint_temp(self.home_id, self.room_id)
                if not is_fahrenheit:
                    if room_temp is not None:
                        self.node.setDriver('CLITEMP', round(room_temp, 1), True, False, 4)
                        valid_data = True
                    if sp_temp is not None:
                        self.node.setDriver('CLISPH', round(int(sp_temp * 2) / 2, 1), True, False, 4)
                        valid_data = True
                else:
                    if room_temp is not None:
                        self.node.setDriver('CLITEMP', round(int(2 * (room_temp * 9 / 5 + 32)) / 2, 1), True, False, 17)
                        valid_data = True
                    if sp_temp is not None:
                        self.node.setDriver('CLISPH', round(int(2 * (sp_temp * 9 / 5 + 32)) / 2, 1), True, False, 17)
                        valid_data = True

                sp_mode = self.myNetatmo.get_room_setpoint_mode(self.home_id, self.room_id)
                if sp_mode is not None:
                    mode_val = self.t_mode2ISY(sp_mode)
                    if mode_val != 99:
                        self.node.setDriver('CLIMD', mode_val)
                        valid_data = True

                heat_req = self.myNetatmo.get_room_heat_power_request(self.home_id, self.room_id)
                if heat_req is not None:
                    self.node.setDriver('GV0', heat_req, True, False, 0)
                    valid_data = True

                open_win = self.myNetatmo.get_room_open_window(self.home_id, self.room_id)
                if open_win is not None:
                    self.node.setDriver('GV1', self.bool2ISY(open_win), True, False, 2)
                    valid_data = True

                anticipating = self.myNetatmo.get_room_anticipating(self.home_id, self.room_id)
                if anticipating is not None:
                    self.node.setDriver('GV2', self.bool2ISY(anticipating), True, False, 2)
                    valid_data = True

                if valid_data:
                    last_ts = self.myNetatmo.get_last_update_time(self.home_id)
                    if last_ts is not None:
                        self.node.setDriver('GV3', int(last_ts), True, True, 151)
            else:
                self.node.setDriver('ST', 0)




    def set_setpoint(self, command):
        #{'address': 'room3956476596', 'cmd': 'SETPOINT', 'query': {'STEMP.uom17': '44.6', 'SPMODE.uom25': '0', 'ACTIVET.uom44': '0'}}
        logging.debug('set_set_point {} called'.format(command))
        t_stop = 0
        Ctemp = None
        query = (command or {}).get('query') or {}
        if 'STEMP.uom17' in query or 'stemp.uom17' in query:
            Ftemp = float(query.get('STEMP.uom17', query.get('stemp.uom17')))
            Ctemp = round(int((Ftemp - 32)*5/9*2)/2, 1)
            #logging.debug('F 2 Celcius {}  {}'.format(Ftemp, Ctemp))
        elif 'STEMP.uom4' in query or 'stemp.uom4' in query:    
            Ctemp = round(int(float(query.get('STEMP.uom4', query.get('stemp.uom4')))*2)/2,1)
            #logging.debug('Celcius {}'.format(Ctemp))
        else:
            logging.error('something went wrong in set_setpoint {}'.format(query))
        spmode_raw = query.get('SPMODE.uom25', query.get('spmode.uom25', 0))
        mode = self.ISY2sp_mode(int(spmode_raw if spmode_raw is not None else 0))
        if mode == 'manual' and Ctemp is None:
            logging.error('set_setpoint missing target temperature for manual mode: {}'.format(query))
            return
        active_raw = query.get('ACTIVET.uom44', query.get('active_t.uom44', 0))
        active_min = int(active_raw if active_raw is not None else 0)
        if active_min != 0:
            t_now = int(time.time())
            t_stop = t_now + 60*active_min
            logging.debug('time : {} {}'.format(t_now, t_stop))            
        res = self.myNetatmo.execute_set_setpoint(self.home_id, self.room_id, Ctemp, mode, t_stop)
        try:
            if res and res.get('status') == 'ok':
                self.update()
        except Exception:
            logging.error('set_setpoint failed')  

    def set_opmode(self, command):
        # {'address': 'room3956476596', 'cmd': 'OPMODE', 'value': '1', 'uom': '25', 'query': {}}
        logging.debug('set_opmode {} called'.format(command))
        t_stop = 0
        query = (command or {}).get('query') or {}
        opmode_raw = query.get('OPMODE.uom25', query.get('opmode.uom25'))
        if opmode_raw is None:
            logging.error('something went wrong in set_opmode {}'.format(query))
            return
        mode = self.ISY2op_mode(int(opmode_raw))
        active_raw = query.get('ACTIVET.uom44', query.get('active_t.uom44', 0))
        active_min = int(active_raw if active_raw is not None else 0)
        if active_min != 0:
            t_now = int(time.time())
            t_stop = t_now + 60*active_min
            logging.debug('time : {} {}'.format(t_now, t_stop))
        res = self.myNetatmo.execute_set_mode(self.home_id, mode, t_stop)
        try:
            if res and res.get('status') == 'ok':
                self.update()
        except Exception:
            logging.error('set_opmode failed')    

    commands = {        
                'UPDATE'    : update,
                'SETPOINT'  : set_setpoint,
                'OPMODE'    : set_opmode,
                }

        
