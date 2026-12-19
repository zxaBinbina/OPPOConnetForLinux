'use strict';

// Request paths and topics come from the original background.js modules 16/51/82.
const TOPICS = Object.freeze({main: 'Oplus_MacConnect',
  notificationPublisher: 'Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber',
  notificationSubscriber: 'Oplus_HeySynergy_PcConnect_SyncNotification_Publisher'});

class DspClient {
  constructor(transport) {
    this.transport = transport;
    this.appId = null;
  }

  async action(name, parameters, scope = 1, timeout = 10000) {
    if (!/^[a-z_]+$/.test(name)) throw new Error('Invalid DSP action');
    const encoded = Buffer.from(typeof parameters === 'string' ? parameters : JSON.stringify(parameters), 'utf8').toString('base64');
    // The original DSP dispatcher consumes raw base64, not form-urlencoded data.
    return this.send({method: 'GET', path: `/${name}?scope=${scope}&params=${encoded}`, timeout});
  }

  async send(options) {
    const response = await this.transport.http(options);
    if (response.statusCode < 200 || response.statusCode >= 300) throw new Error('DSP HTTP status: ' + response.statusCode);
    return response.body;
  }

  initialize(userPath) {return this.action('init', {user_path: userPath}, 1, 20000);}
  registerApp(name = 'O+Connect') {return this.action('register_app', {app_name: name});}
  localDevice() {return this.send({method: 'GET', path: '/get_local_device?scope=2&params='});}
  localIp(deviceId) {this.requireDevice(deviceId); return this.action('get_channel_local_ip_with_device_id', deviceId);}
  remoteDevice(deviceId) {
    this.requireDevice(deviceId);
    return this.send({method: 'GET', path: '/get_remote_device?' + new URLSearchParams({scope: '1', params: deviceId})});
  }
  setAppId(appId) {
    if (!Number.isSafeInteger(appId) || appId < 1) throw new Error('Invalid registered app id');
    this.appId = appId;
  }
  requireApp() {if (this.appId === null) throw new Error('DSP app has not been registered');}
  requireDevice(deviceId) {if (typeof deviceId !== 'string' || !deviceId.trim()) throw new Error('A target device id is required');}
  createPublisher(topic) {this.requireApp(); return this.action('create_publisher', {app_id: this.appId, topic_name: topic, topic_tag: 0});}
  createSubscriber(topic) {this.requireApp(); return this.action('create_subscribe', {app_id: this.appId, topic_name: topic, topic_tag: 0});}
  async configureTopics() {
    await this.createPublisher(TOPICS.main);
    await this.createSubscriber(TOPICS.main);
    await this.createPublisher(TOPICS.notificationPublisher);
    await this.createSubscriber(TOPICS.notificationSubscriber);
  }
  publish(topic, message, deviceIds) {
    this.requireApp();
    if (!Array.isArray(deviceIds) || !deviceIds.length) throw new Error('At least one target device is required');
    deviceIds.forEach(id => this.requireDevice(id));
    return this.send({method: 'POST', path: '/publish_message_to_device?scope=1', body: {
      app_id: this.appId, topic_tag: 0, topic_name: topic,
      msg: JSON.stringify(message), device_ids: [...new Set(deviceIds)],
    }});
  }
}

function parseDatabusEvent(value) {
  const event = typeof value === 'string' ? JSON.parse(value) : value;
  if (!event || typeof event !== 'object' || Array.isArray(event)) throw new Error('Invalid databus event');
  if (event.event !== 'on_topic_received') return event;
  const message = typeof event.topic_message === 'string' ? JSON.parse(event.topic_message) : event.topic_message;
  if (!message || typeof message !== 'object' || Array.isArray(message)) throw new Error('Invalid topic message');
  return {...event, message};
}

module.exports = {DspClient, TOPICS, parseDatabusEvent};
