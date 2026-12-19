'use strict';

const fs = require('node:fs');
const {StringDecoder} = require('node:string_decoder');

// Use project-local files for messages across Wine's Windows stdio boundary.
function incrementalReader(filePath, onText) {
  let offset = 0;
  let decoder = new StringDecoder('utf8');
  return () => {
    let file;
    try {
      file = fs.openSync(filePath, 'r');
      const size = fs.fstatSync(file).size;
      if (size < offset) {offset = 0; decoder = new StringDecoder('utf8');}
      let budget = 256 * 1024;
      while (offset < size && budget > 0) {
        const data = Buffer.alloc(Math.min(64 * 1024, size - offset, budget));
        const bytes = fs.readSync(file, data, 0, data.length, offset);
        if (!bytes) break;
        offset += bytes; budget -= bytes;
        const text = decoder.write(data.subarray(0, bytes));
        if (text) onText(text);
      }
    } catch (error) {if (error.code !== 'ENOENT') throw error;}
    finally {if (file !== undefined) fs.closeSync(file);}
  };
}

module.exports = {incrementalReader};
