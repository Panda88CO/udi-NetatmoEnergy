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
from netatmo_core import NetatmoWatchdogMixin, NetatmoWebhookControllerMixin
from  udiNetatmoEnergyRoom import udiNetatmoEnergyRoom
#from nodes.controller import Controller
#from udi_interface import logging, Custom, Interface
version = '0.3.5'

#polyglot = None
#myNetatmo = None
#controller = None

#id = 'controller'
#drivers = [
#        {'driver': 'ST', 'value':0, 'uom':2},
#        ]

class NetatmoController(udi_interface.Node, NetatmoWebhookControllerMixin, NetatmoWatchdogMixin):
    from udiNetatmoLib import bool2ISY, t_mode2ISY, node_queue, wait_for_node_done, prepare_node_adr, con_state2ISY, convert_temp_unit, heartbeat, apply_profile_driver_names, update_dynamic_profile

    def __init__(self, polyglot, primary, address, name):
        super(NetatmoController, self).__init__(polyglot, primary, address, name)
        logging.debug('NetatmoController Initializing')
        logging.setLevel(10)
        self.poly = polyglot

        self.id = 'CONTROLLER'
        self.drivers = [
            {'driver': 'ST', 'value': 0, 'uom': 25, 'name': 'NodeServer State'},
            {'driver': 'GV28', 'value': 0, 'uom': 151, 'name': 'Last Update'},
            {'driver': 'GV29', 'value': 99, 'uom': 25, 'name': 'Connection Status'},
            {'driver': 'GV30', 'value': 0, 'uom': 25, 'name': 'Webhook Test'},
        ]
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
        self.home_ids = {}
        self.myNetatmo = NetatmoCloud(self.poly, 'read_thermostat write_thermostat')
        self.hb  = 0
        self._init_webhook_state('NetatmoEnergy', test_timeout=5)
        self._init_watchdog_state()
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
        self.poly.subscribe(self.poly.WEBHOOK, self.webhook)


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
        while not self.configDone:
            time.sleep(1)
            logging.debug('Waiting for PG3x CONFIGDONE to complete')

        # Load dynamic profile and add controller node only after PG3x initialization (CONFIGDONE) is complete
        self.update_dynamic_profile(self.myNetatmo.temp_unit)
        self._ensure_controller_node()

        # Start ISY Portal webhook listener and perform initial loopback test
        self.init_webhook()
        self.poly.Notices['webhook'] = 'Checking webhook connection'
        self.webhook_test()
        test_time = 0
        while self.webhookSuccess == 'Unknown' and test_time < self.webhookTestTimeoutSeconds:
            logging.debug(f'Waiting for webhook test to complete ({self.webhookSuccess})')
            time.sleep(1)
            test_time += 1
        if self.webhookSuccess != 'Success':
            logging.warning('Webhook test did not succeed - operating in polling mode until portal connection is ready')
            self.poly.Notices['webhook'] = (
                'Webhook test failed - enable PG3 Remote Connection at https://my.isy.io '
                '(Select Tool | PG3 | Remote connection) for real-time updates'
            )
            self.node.setDriver('GV29', 0, True, False)
        elif 'webhook' in self.poly.Notices:
            self.poly.Notices.delete('webhook')

        while not (self.configDone and self.myNetatmo.customParamsDone() and self.myNetatmo.customNsDone()):
            time.sleep(2)
            logging.debug('Waiting for config to complete {} {} {}'.format(self.configDone, self.myNetatmo.customParamsDone(),  self.myNetatmo.customNsDone()))

        self.update_dynamic_profile(self.myNetatmo.temp_unit)

        while not self.myNetatmo.authendicated():
            self._last_pg3_activity_ts = time.monotonic()
            if self.myNetatmo.needs_oauth_credentials():
                logging.error(
                    'OAuth client_id/client_secret are missing or placeholders. '
                    'Configure real OAuth credentials in the PG3 Store or add valid '
                    'clientID and clientSecret in Custom Configuration Parameters, save, and restart.'
                )
                self.myNetatmo.refresh_credential_notice()
            else:
                logging.warning('Access token is not yet available. Please authenticate.')
                if 'client' in self.poly.Notices:
                    self.poly.Notices.delete('client')
                if 'auth' not in self.poly.Notices:
                    self.poly.Notices['auth'] = 'Please initiate authentication'
            time.sleep(5)

        time.sleep(1)
        if 'auth' in self.poly.Notices:
            self.poly.Notices.delete('auth')
        if 'client' in self.poly.Notices:
            self.poly.Notices.delete('client')

        self.home_list = []
        self._discover_and_populate_homes()
        if not self.home_ids:
            for attempt in range(1, 4):
                logging.warning(f'No homes returned from Netatmo (attempt {attempt}/3); retrying in 5s...')
                time.sleep(5)
                if self._discover_and_populate_homes():
                    break

        self.temp_unit = self.convert_temp_unit(self.myNetatmo.temp_unit)
        logging.debug('TEMP_UNIT: {}'.format(self.temp_unit ))

        while not (self.myNetatmo.customParamsDone() and self.myNetatmo.customNsDone() and self.configDone):
            logging.info('Waiting for configuration to complete')
            time.sleep(1)

        if self.webhookSuccess != 'Success' and self.home_ids:
            logging.info('Retrying webhook test after network/API connection established')
            self.webhook_test()
            test_time = 0
            while self.webhookSuccess == 'Unknown' and test_time < self.webhookTestTimeoutSeconds:
                time.sleep(1)
                test_time += 1

        self.webhook_registered = self.myNetatmo.add_webhook()
        self.node.setDriver('GV29', 1 if (self.webhook_registered and self.webhookSuccess == 'Success') else 0, True, False)

        #update data
        any_valid = False
        for home in self.home_list:
            if self._has_valid_home_status(self.myNetatmo.get_home_status(home['id'])):
                any_valid = True
        if any_valid:
            self.node.setDriver('GV28', int(time.time()), True, False, 151)
        self.addNodes()
        self._start_webhook_worker()
        self._start_watchdog()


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
        if getattr(self, 'home_ids', None):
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
        else:
            logging.warning('No homes discovered from Netatmo API; skipping node cleanup to preserve existing nodes')

        self.nodeDefineDone = True

    def _has_valid_home_status(self, status) -> bool:
        return (
            isinstance(status, dict)
            and ('rooms' in status or 'modules' in status)
            and 'error' not in status
        )

    def update_ISY_data(self):
        logging.info('update_ISY_data executing:')
        nodes = self.poly.nodes()
        for nde in nodes:
            if nde.address != 'controller':   # but not the setup node
                logging.debug('updating node {} data'.format(nde))
                nde.updateISYdrivers()

    def customParamsHandler(self, userParams):
        prev_unit = self.temp_unit
        self.myNetatmo.customParamsHandler(userParams)
        self.temp_unit = self.convert_temp_unit(self.myNetatmo.temp_unit)
        if self.configDone:
            self.update_dynamic_profile(self.myNetatmo.temp_unit)
            if self.nodeDefineDone and self.temp_unit != prev_unit:
                self.update_ISY_data()

    def configDoneHandler(self):
        # We use this to discover devices, or ask to authenticate if user has not already done so
        if (
            self.myNetatmo.customParamsDone()
            and not self.myNetatmo.needs_oauth_credentials()
            and 'client' in self.poly.Notices
        ):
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

    def _handle_webhook_message(self, payload):
        logging.info(f'[WEBHOOK WORKER] Processing payload: {payload}')
        self.node.setDriver('GV29', 1, True, False)
        updated_homes = self.myNetatmo.process_webhook_data(payload)
        targets = getattr(self.myNetatmo, 'last_webhook_targets', None) or {}
        target_rooms = targets.get('rooms', set())
        target_modules = targets.get('modules', set())
        target_homes = targets.get('homes', set())
        no_specific_targets = not (target_rooms or target_modules or target_homes)
        logging.info(
            f'[WEBHOOK WORKER] process_webhook_data returned updated homes={updated_homes}, '
            f'rooms={target_rooms}, modules={target_modules}'
        )
        if self.nodeDefineDone and updated_homes:
            now_ts = int(time.time())
            self.node.setDriver('GV28', now_ts, True, False, 151)
            for nde in self.poly.nodes():
                if nde.address == 'controller':
                    continue
                nde_home = getattr(nde, 'home_id', None)
                if nde_home is not None and nde_home not in updated_homes:
                    continue
                if hasattr(nde, 'room_id'):
                    should_update = (
                        (nde_home, str(nde.room_id)) in target_rooms
                        or nde_home in target_homes
                        or no_specific_targets
                    )
                elif hasattr(nde, 'valve_id'):
                    should_update = (
                        (nde_home, str(nde.valve_id)) in target_modules
                        or nde_home in target_homes
                        or no_specific_targets
                    )
                else:
                    should_update = True
                if should_update:
                    logging.info(f'[WEBHOOK WORKER] Updating ISY drivers for node {nde.address} ({nde.name})')
                    nde.updateISYdrivers()
            logging.info(f'[WEBHOOK WORKER] Finished updating targeted ISY drivers for homes: {updated_homes}')

    def _discover_and_populate_homes(self) -> bool:
        self.home_ids = self.myNetatmo.get_energy_homes()
        if not self.home_ids:
            return False
        self.node.setDriver('ST', 1, True, False)
        self.home_list = []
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
        return True

    def _recover_homes_if_needed(self) -> bool:
        if self.home_ids:
            return False
        logging.info('No Netatmo homes discovered yet; retrying home discovery...')
        if not self._discover_and_populate_homes():
            return False
        any_valid = False
        for home in self.home_list:
            if self._has_valid_home_status(self.myNetatmo.get_home_status(home['id'])):
                any_valid = True
        if any_valid:
            self.node.setDriver('GV28', int(time.time()), True, False, 151)
        self.addNodes()
        if self.webhookSuccess != 'Success':
            self.webhook_test()
        if not self.webhook_registered:
            self.webhook_registered = self.myNetatmo.add_webhook()
        self.node.setDriver('GV29', 1 if (self.webhook_registered and self.webhookSuccess == 'Success') else 0, True, False)
        return True

    def update(self, command=None):
        self.updateISYdrivers()
        if self.nodeDefineDone:
            self._recover_homes_if_needed()
            any_valid = False
            for home in self.home_list:
                if self._has_valid_home_status(self.myNetatmo.get_home_status(home['id'])):
                    any_valid = True
            if any_valid:
                self.node.setDriver('GV28', int(time.time()), True, False, 151)
            self.update_ISY_data()
              
    def updateISYdrivers(self):
        try:
            self.node.setDriver('ST', 1, True, False)
        except Exception:
            logging.error('eISY/Polisy appears offline')
            self.node.setDriver('ST', 0, True, False)

    def setOffline(self):
        if self.node is not None:
            self.node.setDriver('ST', 0, True, False)


    def systemPoll (self, polltype):
        self._last_pg3_activity_ts = time.monotonic()
        if not self.nodeDefineDone:
            logging.info('System Poll - Waiting for all nodes to be added')
            return
        self._mark_poll_start(polltype)
        try:
            logging.info('System Poll executing: {}'.format(polltype))
            nodes = self.poly.nodes()
            if nodes:
                try:
                    if not self.home_ids and self._recover_homes_if_needed():
                        nodes = self.poly.nodes()
                    if 'longPoll' in polltype:
                        self.myNetatmo.authendicated()
                        if self.webhookSuccess != 'Success':
                            self.webhook_test()
                        if not self.webhook_registered:
                            self.webhook_registered = self.myNetatmo.add_webhook()
                        self.node.setDriver('GV29', 1 if (self.webhook_registered and self.webhookSuccess == 'Success') else 0, True, False)
                        self.myNetatmo.get_homes_info()
                        any_valid = False
                        for home in self.home_list:
                            if self._has_valid_home_status(self.myNetatmo.get_home_status(home['id'])):
                                any_valid = True
                        if any_valid:
                            self.node.setDriver('GV28', int(time.time()), True, False, 151)

                        for nde in nodes:
                            if nde.address != 'controller':   # but not the setup node
                                logging.debug('updating node {} data'.format(nde))
                                nde.updateISYdrivers()

                    if 'shortPoll' in polltype:
                        self.heartbeat()
                        any_valid = False
                        for home in self.home_list:
                            if self._has_valid_home_status(self.myNetatmo.get_home_status(home['id'])):
                                any_valid = True
                        if any_valid:
                            self.node.setDriver('GV28', int(time.time()), True, False, 151)
                        for nde in nodes:
                            if nde.address != 'controller':   # but not the setup node
                                logging.debug('updating node {} data'.format(nde))
                                nde.updateISYdrivers()
                except Exception as e:
                        logging.error('Exeption occcured : {}'.format(e))
        finally:
            self._mark_poll_end()
    
 

    def stopHandler(self):
        self._stop_watchdog()
        self._stop_webhook_worker()
        if self.node is not None:
            self.node.setDriver('GV29', 0, True, False)
        # Set nodes offline
        for node in self.poly.nodes():
            if hasattr(node, 'setOffline'):
                node.setOffline()
        self.poly.stop()
        
    commands = {        
                    'UPDATE'    : update,
                    'TESTCON'   : NetatmoWebhookControllerMixin.webhook_test,
                    'RESTART'   : NetatmoWatchdogMixin.restart,
    }

if __name__ == "__main__":
    try:
        logging.info ('starting')
        logging.info('Starting Netatmo Controller')
        polyglot = udi_interface.Interface([], {"enableWebhook": True})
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



