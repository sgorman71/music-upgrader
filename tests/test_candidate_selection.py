"""Candidate selection survives live result refreshes without a JS dependency."""
import shutil
import subprocess
import unittest
from pathlib import Path


class CandidateSelectionTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is unavailable; browser selection check runs locally')
    def test_selection_requires_review_and_survives_until_success(self):
        program = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const boxes = [{value:'7', checked:false}, {value:'8', checked:false}];
const events = {}, saved = {'music-upgrader-candidates-scan':'["7"]'};
const form = {querySelectorAll:() => boxes, addEventListener:(event,fn) => events[event] = fn};
let reloads = 0, refresh, delay, running='true', eligible='7,8,9';
const controls = {'selection-clear':{addEventListener:(event,fn)=>events.clear=fn},
  'selection-count':{},'selection-review':{}};

const context = {
 document:{getElementById:id => id === 'candidate-state' ? {dataset:{scanId:'scan',running,eligible}} : id === 'candidate-selection' ? form : controls[id], querySelectorAll:() => []},
 sessionStorage:{getItem:key => saved[key], setItem:(key,value) => saved[key]=value, removeItem:key => delete saved[key]},
 window:{location:{reload:() => reloads++}}, setTimeout:(fn,ms) => {refresh=fn;delay=ms}
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
assert.strictEqual(delay,undefined);
assert.strictEqual(boxes[0].checked, true);
boxes[1].checked=true; events.change();
assert.deepStrictEqual(JSON.parse(saved['music-upgrader-candidates-scan']), ['7','8']);
assert.strictEqual(reloads, 0);
events.change({target:{getAttribute:()=>'candidate-filters'}});
assert.strictEqual(reloads, 0);
const review = [];
saved['music-upgrader-candidates-scan']='["7","8","9"]';
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
assert.match(controls['selection-count'].textContent,/3 selected · 1 hidden/);
events.formdata({formData:{append:(name,id)=>review.push([name,id])}});
assert.deepStrictEqual(review,[['album_ids','9']]);
assert.strictEqual(saved['music-upgrader-candidates-scan'], '["7","8","9"]');
eligible='7,8';
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
assert.strictEqual(saved['music-upgrader-candidates-scan'], '["7","8"]');
events.clear();
assert.strictEqual(saved['music-upgrader-candidates-scan'], undefined);
assert.strictEqual(controls['selection-review'].disabled,true);
context.sessionStorage.getItem=()=>{throw Error('unavailable')};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
boxes[0].checked=true; events.change();
assert.match(controls['selection-count'].textContent,/1 selected on this page only/);
assert.strictEqual(delay,undefined);
'''
        script = Path(__file__).resolve().parents[1] / 'src/music_upgrader/static/candidates.js'
        subprocess.run(['node', '-e', program, str(script)], check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node is unavailable; browser group check runs locally')
    def test_preview_group_controls_preserve_waiting_rows_and_require_valid_selection(self):
        program = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const boxes = [
 {checked:true, disabled:false, dataset:{recommended:'true'}},
 {checked:false, disabled:false, dataset:{recommended:'false'}},
 {checked:false, disabled:true, dataset:{recommended:'false'}}
];
const events={}, controls={}, count={textContent:''}, recommended={}, keep={};
const resolution={
 querySelectorAll:() => boxes.filter(box=>box.checked),
 querySelector:selector=>selector.includes('recommended')?recommended:keep,
 addEventListener:(event,fn)=>events[event]=fn
};
const buttons=['all','none'].map(value=>({dataset:{selectGroup:value},addEventListener:(event,fn)=>controls[value]=fn}));
const group={querySelector:()=>({}), querySelectorAll:selector=>selector.includes('data-select-group')?buttons:boxes.filter(box=>!box.disabled)};
const context={document:{getElementById:id=>id==='backlog-resolution'?resolution:id==='backlog-selected-count'?count:null,
 querySelectorAll:()=>[group]}};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
assert.strictEqual(recommended.disabled,false);assert.strictEqual(keep.disabled,false);
controls.all();
assert.strictEqual(boxes[0].checked,true);assert.strictEqual(boxes[1].checked,true);assert.strictEqual(boxes[2].checked,false);
assert.strictEqual(recommended.disabled,true);assert.strictEqual(keep.disabled,false);
assert.strictEqual(count.textContent,'2 albums selected.');
controls.none();
assert.strictEqual(boxes[0].checked,false);assert.strictEqual(boxes[1].checked,false);assert.strictEqual(boxes[2].checked,false);
assert.strictEqual(recommended.disabled,true);assert.strictEqual(keep.disabled,true);
'''
        script = Path(__file__).resolve().parents[1] / 'src/music_upgrader/static/candidates.js'
        subprocess.run(['node', '-e', program, str(script)], check=True, capture_output=True, text=True)
