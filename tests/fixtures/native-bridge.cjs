'use strict';

module.exports = {
  echo(value) {console.log('native diagnostic text'); return value;},
  callbacks(value, callback) {
    callback('first', value);
    setTimeout(() => callback('second', value), 20);
    return 'started';
  },
  reject() {throw Object.assign(new Error('native request failed'), {code: 'NATIVE_FAILURE'});},
  never() {return new Promise(() => {});},
  terminate() {process.exit(17);},
};
