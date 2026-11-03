#!/usr/bin/env python3

"""
Polyglot v3 node server
Copyright (C) 2023 Universal Devices

MIT License
"""
import time
import threading
import traceback
import re
import sys

try:
    import udi_interface
    logging = udi_interface.LOGGER
    Custom = udi_interface.Custom
except ImportError:
    import logging
    logging.basicConfig(level=logging.DEBUG)

#from NetatmoOauth import NetatmoCloud
from NetatmoOauthEnergy import NetatmoCloud
from  udiNetatmoEnergyRoom import udiNetatmoEnergyRoom
#from nodes.controller import Controller
#from udi_interface import logging, Custom, Interface
version = '0.2.2'

#polyglot = None
#myNetatmo = None
#controller = None

#id = 'controller'
#drivers = [
#        {'driver': 'ST', 'value':0, 'uom':2},
#        ]

class NetatmoController(udi_interface.Node):
    from udiNetatmoLib import bool2ISY, t_mode2ISY, node_queue, wait_for_node_done, prepare_node_adr, con_state2ISY, convert_temp_unit, heartbeat, apply_profile_driver_names, update_dynamic_profile

    def __init__(self, polyglot, primary, address, name):
        super(NetatmoController, self).__init__(polyglot, primary, address, name)
        logging.debug('NetatmoController Initializing')
        logging.setLevel(10)
        self.poly = polyglot

        self.id = 'CONTROLLER'
        self.drivers =  [ {'driver': 'ST', 'value':0, 'uom':25, 'name': 'NodeServer State'}, ]
        self.apply_profile_driver_names()
        self.accessTokenEn = True
        self.accessToken = None
        self.nodeDefineDone = False
        self.configDone = False
        self._controller_added = False
        self._start_lock = threading.Lock()
        self.name = name
        self.primary = primary
        self.address = address
        self.node = self
        self.temp_unit = 0
        self.nodes_in_db = []
        self.myNetatmo = NetatmoCloud(self.poly, 'read_thermostat write_thermostat')
        self.hb  = 0
        #logging.debug('testing 1')
        #self.customParameters = Custom(self.poly, 'customparams')
        self.n_queue = []
        #logging.debug('drivers : {}'.format(self.drivers))
        self.poly.subscribe(self.poly.STOP, self.stopHandler)
        self.poly.subscribe(self.poly.START, self.start, address)
        self.poly.subscribe(self.poly.CUSTOMPARAMS, self.customParamsHandler)
        #self.poly.subscribe(self.poly.CUSTOMDATA, self.myNetatmo.customDataHandler)
        self.poly.subscribe(self.poly.CUSTOMNS, self.myNetatmo.customNsHandler)
        self.poly.subscribe(self.poly.OAUTH, self.myNetatmo.oauthHandler)
        self.poly.subscribe(self.poly.CONFIGDONE, self.configDoneHandler)
        self.poly.subscribe(self.poly.ADDNODEDONE, self.node_queue)
        self.poly.subscribe(self.poly.POLL, self.systemPoll)


        self.home_list = []
        #logging.debug('testing 2')

        # Dynamic profile update and node additions are deferred until after PG3x initialization (CONFIGDONE)
        self.poly.ready()
       

    def _ensure_controller_node(self):
        if not self.configDone:
            logging.info('Deferring controller node addition until PG3x completes initialization (CONFIGDONE)')
            return False
        with self._start_lock:
            if not self._controller_added:
                self._controller_added = True
                self.poly.addNode(self)
                self.wait_for_node_done()
                self.node = self.poly.getNode(self.address) or self
        return True

    def start(self):
        logging.info('Executing start')
        #self.myNetatmo = NetatmoWeather(self.poly)
        #self.accessToken = self.myNetatmo.getAccessToken()
        #logging.debug('Waiting start: {} {} {}'.format(self.configDone, self.myNetatmo.customParamsDone(), self.myNetatmo.customNsDone()))
        while not self.configDone:
            time.sleep(1)
            logging.debug('Waiting for PG3x CONFIGDONE to complete')

        # Load dynamic profile and add controller node only after PG3x initialization (CONFIGDONE) is complete
        self.update_dynamic_profile(self.myNetatmo.temp_unit)
        self._ensure_controller_node()

        while not (self.configDone and self.myNetatmo.customParamsDone() and self.myNetatmo.customNsDone()):
        #while not (self.configDone):
            time.sleep(2)
            logging.debug('Waiting for config to complete {} {} {}'.format(self.configDone, self.myNetatmo.customParamsDone(),  self.myNetatmo.customNsDone()))
        #time.sleep(1)
        #if self.refreshToken and self.client_ID and self.client_SECRET:
        #    self.myNetatmo._insert_refreshToken(self.refreshToken, self.client_ID, self.client_SECRET)
        #    logging.debug('AccessToken = {}'.format(self.accessToken))

        self.update_dynamic_profile(self.myNetatmo.temp_unit)

            
        while not self.myNetatmo.authendicated():
            logging.warning('Access token is not yet available. Please authenticate.')
            if 'auth' not in self.poly.Notices:
                self.poly.Notices['auth'] = 'Please initiate authentication'
            time.sleep(5)            

        
        time.sleep(1)
        self.poly.Notices.clear()    

        self.home_list = []
        self.home_ids = self.myNetatmo.get_energy_homes()
        if self.home_ids:
            self.node.setDriver('ST', 1, True, True)


        for home_id in self.home_ids:
            logging.debug('home-id {}'.format(home_id))
            home = self.home_ids[home_id]
            logging.debug('home {}'.format(home))
            if home['name'] not in self.myNetatmo.customParameters:
                self.myNetatmo.customParameters[home['name']] = 1
                self.home_list.append(home)
                logging.info('Adding {} to node new'.format(home['name']))                
            else:
                if int(self.myNetatmo.customParameters[home['name']]) == 1:
                    self.home_list.append(home)
                    logging.info('Adding {} to node'.format(home['name']))
   
        self.temp_unit = self.convert_temp_unit(self.myNetatmo.temp_unit)
        logging.debug('TEMP_UNIT: {}'.format(self.temp_unit ))

        while not (self.myNetatmo.customParamsDone() and self.myNetatmo.customNsDone() and self.configDone):
            logging.info('Waiting for configuration to complete')
            time.sleep(1)
        #update data
        for home in self.home_list:
            self.myNetatmo.get_home_status(home['id'])
        self.addNodes()


    def addNodes(self):
        if not self.configDone:
            logging.info('Deferring addNodes until PG3x completes initialization (CONFIGDONE)')
            return
        logging.info('Adding rooms of selected homes')
        selected = False
        #primary_gateway_list = ['NAPlug'] # controller is there for sure 
        node_adr_list = [self.address]
        for indx in range(0,len(self.home_list)):
            home = self.home_list[indx]
            logging.debug('Adding energy rooms  {}'.format(home))
            home_name = self.poly.getValidName(home['name'])
            if 'rooms' in home:
                for room_indx in range(0,len(home['rooms'])):
                    room = home['rooms'][room_indx]
                    # check if control valve is on room:
                    valve_found = False
                    if 'module_ids' in room and 'modules' in home:
                        for mod_id in room['module_ids']:
                            for mod_idx in range(0,len(home['modules'])):
                                #logging.debug('Parsing valves {} {}'.format(mod_id,home['modules'][mod_idx] ))
                                if home['modules'][mod_idx]['id'] == mod_id and home['modules'][mod_idx]['type'] in ('NRV', 'NATherm1', 'OTM', 'BNS'):
                                    valve_found = True
                                    valve_adr = self.poly.getValidAddress(self.prepare_node_adr(mod_id, 14))
                                    node_adr_list.append(valve_adr)
                    if valve_found:
                        room_name = self.poly.getValidName(room['name'])
                        node_name = home_name+'-'+room_name
                        #self.room_id = room['id']
                        room_node = 'room'+self.prepare_node_adr(room['id'], 10)
                        node_address = self.poly.getValidAddress(room_node)
                        logging.debug('adding room node : {} {} {} {} {} {}'.format(node_address, node_address, node_name,  self.myNetatmo, home, room['id']))
                        temp = udiNetatmoEnergyRoom(self.poly, node_address, node_address, node_name,  self.myNetatmo, home, room['id'])
                        node_adr_list.append(node_address)
                        while not temp.node_ready:
                            logging.debug( 'Waiting for node {}-{} to be ready'.format(home['id'], node_name))
                            time.sleep(2)
            
        #removing unused nodes
        while not self.configDone:
            logging.info('Waiting for config to comlete')
            time.sleep(1)
        #logging.debug('Checking for nodes not used - node list {} - {} {}'.format(node_adr_list, len(self.nodes_in_db), self.nodes_in_db))
        for nde in range(0, len(self.nodes_in_db)):
            node = self.nodes_in_db[nde]

            logging.debug('Scanning db for extra nodes : {}'.format(node))
            if node['primaryNode'] not in node_adr_list:
                logging.debug('Removing primary node : {} {}'.format(node['name'], node))
                self.poly.delNode(node['address'])
            elif node['address'] not in node_adr_list:
                logging.debug('Removing sub node : {} {}'.format(node['name'], node))
                self.poly.delNode(node['address'])

        self.nodeDefineDone = True

    def update_ISY_data(self):
        logging.info('update_ISY_data executing:')
        nodes = self.poly.nodes()
        for nde in nodes:
            if nde.address != 'controller':   # but not the setup node
                logging.debug('updating node {} data'.format(nde))
                nde.updateISYdrivers()

    def customParamsHandler(self, userParams):
        self.myNetatmo.customParamsHandler(userParams)
        self.temp_unit = self.convert_temp_unit(self.myNetatmo.temp_unit)
        if self.configDone:
            self.update_dynamic_profile(self.myNetatmo.temp_unit)

    def configDoneHandler(self):
        # We use this to discover devices, or ask to authenticate if user has not already done so
        if self.myNetatmo.customParamsDone() and 'client' in self.poly.Notices:
            self.poly.Notices.delete('client')
        logging.info('configDoneHandler called')
        #self.myNetatmo.updateOauthConfig()
        self.nodes_in_db = self.poly.getNodesFromDb()
        logging.debug('Nodes in Nodeserver - before cleanup: {} - {}'.format(len(self.nodes_in_db),self.nodes_in_db))
        self.configDone = True
        if hasattr(self.poly, 'setCustomParamsDoc'):
            self.poly.setCustomParamsDoc()
        self.update_dynamic_profile(self.myNetatmo.temp_unit)
        self._ensure_controller_node()
        
        #res = self.myNetatmo.get_home_info()
        #logging.debug('retrieved get_home_info data {}'.format(res))

        #res = self.myNetatmo.get_weather_info()
        #logging.debug('retrieved get_weather_info data {}'.format(res))

        #res = self.myNetatmo.get_weather_info2()
        #logging.debug('retrieved get_weather_info2 data2 {}'.format(res))

        #self.poly.discoverDevices()

    def update(self, command):
        self.updateISYdrivers()
              
    def updateISYdrivers(self):
        try:
            self.node.setDriver('ST', 1, True, True)
        except Exception:
            logging.error('eISY/Polisy appears offline')
            self.node.setDriver('ST', 0, True, True)

    def setOffline(self):
        if self.node is not None:
            self.node.setDriver('ST', 0, True, True)


    def systemPoll (self, polltype):
        if not self.nodeDefineDone:
            logging.info('System Poll - Waiting for all nodes to be added')
            return
        logging.info('System Poll executing: {}'.format(polltype))
        nodes = self.poly.nodes()
        if nodes:
        #logging.debug('nodes : {}'.format(nodes))
            try:
                if 'longPoll' in polltype:
                    #Keep token current
                    #self.node.setDriver('GV0', self.temp_unit, True, True)
                    
                    #self.myNetatmo.refresh_token()
                    self.myNetatmo.get_homes_info()
                    for home in self.home_list:
                        self.myNetatmo.get_home_status(home['id'])
                        #self.myNetatmo.update_weather_info_instant(home)


                    #nodes = self.poly.getNodes()
                    for nde in nodes:
                        if nde.address != 'controller':   # but not the setup node
                            logging.debug('updating node {} data'.format(nde))
                            nde.updateISYdrivers()
                                                
                if 'shortPoll' in polltype:
                    self.heartbeat()
                    #self.myNetatmo.refresh_token()
                    for home in self.home_list:
                        self.myNetatmo.get_home_status(home['id'])
                    for nde in nodes:
                        if nde.address != 'controller':   # but not the setup node
                            logging.debug('updating node {} data'.format(nde))
                            nde.updateISYdrivers()
            except Exception as e:
                    logging.error('Exeption occcured : {}'.format(e))
    
 

    def stopHandler(self):
        # Set nodes offline
        for node in self.poly.nodes():
            if hasattr(node, 'setOffline'):
                #node.setDriver('ERR', 1)
                node.setOffline()
        self.poly.stop()
        
    commands = {        
                    'UPDATE'    : update,
    }

if __name__ == "__main__":
    try:
        logging.info ('starting')
        logging.info('Starting Netatmo Controller')
        polyglot = udi_interface.Interface([])
        #polyglot.start('0.2.31')

        polyglot.start({ 'version': version, 'requestId': True })

        # Show the help in PG3 UI under the node's Configuration option (deferred to configDoneHandler)
        #polyglot.setCustomParamsDoc()

        # Update the profile files
        #polyglot.updateProfile()

        # Implements the API calls & Handles the oAuth authentication & token renewals
        #myNetatmo = NetatmoWeather(polyglot)

        # then you need to create the controller node
        NetatmoController(polyglot, 'controller', 'controller', 'Netatmo Energy')

        # subscribe to the events we want
        # polyglot.subscribe(polyglot.POLL, pollHandler)

        # Just sit and wait for events
        polyglot.runForever()

    except (KeyboardInterrupt, SystemExit):
        sys.exit(0)

    except Exception:
        logging.error(f"Error starting Nodeserver: {traceback.format_exc()}")
        polyglot.stop()



