import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from mota.adapters import load_h5mota, screen_h5mota_project
from mota.adapters.h5mota import _STANDARD_FUNCTIONS_SHA256, _STANDARD_PLUGIN_BODIES
from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR, UnsupportedTowerError
from mota.static_solver import solve_tower


OFFICIAL_INIT = (
    "function () {\n\t\tthis._afterLoadResources = function () {\n"
    "\t\t\t// 本函数将在所有资源加载完毕后，游戏开启前被执行\n\t\t}\n\t}"
)


# Official plugin spans from ckcz123/mota-js v2.10.3-release and v2.8-release.
# Keep the original whitespace inside the function bodies.
_V210_PLUGIN_BODIES = {
    "init": OFFICIAL_INIT,
    "drawLight": """function () {

		// 绘制灯光/漆黑层效果。调用方式 core.plugin.drawLight(...)
		// 【参数说明】
		// name：必填，要绘制到的画布名；可以是一个系统画布，或者是个自定义画布；如果不存在则创建
		// color：可选，只能是一个0~1之间的数，为不透明度的值。不填则默认为0.9。
		// lights：可选，一个数组，定义了每个独立的灯光。
		//        其中每一项是三元组 [x,y,r] x和y分别为该灯光的横纵坐标，r为该灯光的半径。
		// lightDec：可选，0到1之间，光从多少百分比才开始衰减（在此范围内保持全亮），不设置默认为0。
		//        比如lightDec为0.5代表，每个灯光部分内圈50%的范围全亮，50%以后才开始快速衰减。
		// 【调用样例】
		// core.plugin.drawLight('curtain'); // 在curtain层绘制全图不透明度0.9，等价于更改画面色调为[0,0,0,0.9]。
		// core.plugin.drawLight('ui', 0.95, [[25,11,46]]); // 在ui层绘制全图不透明度0.95，其中在(25,11)点存在一个半径为46的灯光效果。
		// core.plugin.drawLight('test', 0.2, [[25,11,46,0.1]]); // 创建一个test图层，不透明度0.2，其中在(25,11)点存在一个半径为46的灯光效果，灯光中心不透明度0.1。
		// core.plugin.drawLight('test2', 0.9, [[25,11,46],[105,121,88],[301,221,106]]); // 创建test2图层，且存在三个灯光效果，分别是中心(25,11)半径46，中心(105,121)半径88，中心(301,221)半径106。
		// core.plugin.drawLight('xxx', 0.3, [[25,11,46],[105,121,88,0.2]], 0.4); // 存在两个灯光效果，它们在内圈40%范围内保持全亮，40%后才开始衰减。
		this.drawLight = function (name, color, lights, lightDec) {

			// 清空色调层；也可以修改成其它层比如animate/weather层，或者用自己创建的canvas
			var ctx = core.getContextByName(name);
			if (ctx == null) {
				if (typeof name == 'string')
					ctx = core.createCanvas(name, 0, 0, core._PX_ || core.__PIXELS__, core._PY_ || core.__PIXELS__, 98);
				else return;
			}

			ctx.mozImageSmoothingEnabled = false;
			ctx.webkitImageSmoothingEnabled = false;
			ctx.msImageSmoothingEnabled = false;
			ctx.imageSmoothingEnabled = false;

			core.clearMap(name);
			// 绘制色调层，默认不透明度
			if (color == null) color = 0.9;
			ctx.fillStyle = "rgba(0,0,0," + color + ")";
			ctx.fillRect(0, 0, ctx.canvas.width, ctx.canvas.height);

			lightDec = core.clamp(lightDec, 0, 1);

			// 绘制每个灯光效果
			ctx.globalCompositeOperation = 'destination-out';
			lights.forEach(function (light) {
				// 坐标，半径，中心不透明度
				var x = light[0],
					y = light[1],
					r = light[2];
				// 计算衰减距离
				var decDistance = parseInt(r * lightDec);
				// 正方形区域的直径和左上角坐标
				var grd = ctx.createRadialGradient(x, y, decDistance, x, y, r);
				grd.addColorStop(0, "rgba(0,0,0,1)");
				grd.addColorStop(1, "rgba(0,0,0,0)");
				ctx.beginPath();
				ctx.fillStyle = grd;
				ctx.arc(x, y, r, 0, 2 * Math.PI);
				ctx.fill();
			});
			ctx.globalCompositeOperation = 'source-over';
			// 可以在任何地方（如afterXXX或自定义脚本事件）调用函数，方法为  core.plugin.xxx();
		}
	}""",
    "enemyLevel": """function () {
		// 此插件将提供怪物手册中的怪物境界显示
		// 使用此插件需要先给每个怪物定义境界，方法如下：
		// 点击怪物的【配置表格】，找到“【怪物】相关的表格配置”，然后在【名称】仿照增加境界定义：
		/*
		 "level": {
			  "_leaf": true,
			  "_type": "textarea",
			  "_string": true,
			  "_data": "境界"
		 },
		 */
		// 然后保存刷新，可以看到怪物的属性定义中出现了【境界】。再开启本插件即可。

		// 是否开启本插件，默认禁用；将此改成 true 将启用本插件。
		var __enable = false;
		if (!__enable) return;

		// 这里定义每个境界的显示颜色；可以写'red', '#RRGGBB' 或者[r,g,b,a]四元数组
		var levelToColors = {
			"萌新一阶": "red",
			"萌新二阶": "#FF0000",
			"萌新三阶": [255, 0, 0, 1],
		};

		// 复写 _drawBook_drawName
		var originDrawBook = core.ui._drawBook_drawName;
		core.ui._drawBook_drawName = function (index, enemy, top, left, width) {
			// 如果没有境界，则直接调用原始代码绘制
			if (!enemy.level) return originDrawBook.call(core.ui, index, enemy, top, left, width);
			// 存在境界，则额外进行绘制
			core.setTextAlign('ui', 'center');
			if (enemy.specialText.length == 0) {
				core.fillText('ui', enemy.name, left + width / 2,
					top + 27, '#DDDDDD', this._buildFont(17, true));
				core.fillText('ui', enemy.level, left + width / 2,
					top + 51, core.arrayToRGBA(levelToColors[enemy.level] || '#DDDDDD'), this._buildFont(14, true));
			} else {
				core.fillText('ui', enemy.name, left + width / 2,
					top + 20, '#DDDDDD', this._buildFont(17, true), width);
				switch (enemy.specialText.length) {
					case 1:
						core.fillText('ui', enemy.specialText[0], left + width / 2,
							top + 38, core.arrayToRGBA((enemy.specialColor || [])[0] || '#FF6A6A'),
							this._buildFont(14, true), width);
						break;
					case 2:
						// Step 1: 计算字体
						var text = enemy.specialText[0] + "  " + enemy.specialText[1];
						core.setFontForMaxWidth('ui', text, width, this._buildFont(14, true));
						// Step 2: 计算总宽度
						var totalWidth = core.calWidth('ui', text);
						var leftWidth = core.calWidth('ui', enemy.specialText[0]);
						var rightWidth = core.calWidth('ui', enemy.specialText[1]);
						// Step 3: 绘制
						core.fillText('ui', enemy.specialText[0], left + (width + leftWidth - totalWidth) / 2,
							top + 38, core.arrayToRGBA((enemy.specialColor || [])[0] || '#FF6A6A'));
						core.fillText('ui', enemy.specialText[1], left + (width + totalWidth - rightWidth) / 2,
							top + 38, core.arrayToRGBA((enemy.specialColor || [])[1] || '#FF6A6A'));
						break;
					default:
						core.fillText('ui', '多属性...', left + width / 2,
							top + 38, '#FF6A6A', this._buildFont(14, true), width);
				}
				core.fillText('ui', enemy.level, left + width / 2,
					top + 56, core.arrayToRGBA(levelToColors[enemy.level] || '#DDDDDD'), this._buildFont(14, true));
			}
		}

		// 也可以复写其他的属性颜色如怪物攻防等，具体参见下面的例子的注释部分
		core.ui._drawBook_drawRow1 = function (index, enemy, top, left, width, position) {
			// 绘制第一行
			core.setTextAlign('ui', 'left');
			var b13 = this._buildFont(13, true),
				f13 = this._buildFont(13, false);
			var col1 = left,
				col2 = left + width * 9 / 25,
				col3 = left + width * 17 / 25;
			core.fillText('ui', '生命', col1, position, '#DDDDDD', f13);
			core.fillText('ui', core.formatBigNumber(enemy.hp || 0), col1 + 30, position, /*'red' */ null, b13);
			core.fillText('ui', '攻击', col2, position, null, f13);
			core.fillText('ui', core.formatBigNumber(enemy.atk || 0), col2 + 30, position, /* '#FF0000' */ null, b13);
			core.fillText('ui', '防御', col3, position, null, f13);
			core.fillText('ui', core.formatBigNumber(enemy.def || 0), col3 + 30, position, /* [255, 0, 0, 1] */ null, b13);
		}
	}""",
}

_V28_PLUGIN_BODIES = {
    "init": """function () {

	console.log("插件编写测试");

	// 可以写一些直接执行的代码
	// 在这里写的代码将会在【资源加载前】被执行，此时图片等资源尚未被加载。
	// 请勿在这里对包括bgm，图片等资源进行操作。


	this._afterLoadResources = function () {
		// 本函数将在所有资源加载完毕后，游戏开启前被执行
		// 可以在这个函数里面对资源进行一些操作，比如切分图片等。

		// 这是一个将assets.png拆分成若干个32x32像素的小图片并保存的样例。
		// var arr = core.splitImage("assets.png", 32, 32);
		// for (var i = 0; i < arr.length; i++) {
		//     core.material.images.images["asset"+i+".png"] = arr[i];
		// }

	}

	// 可以在任何地方（如afterXXX或自定义脚本事件）调用函数，方法为 core.plugin.xxx();
	// 从V2.6开始，插件中用this.XXX方式定义的函数也会被转发到core中，详见文档-脚本-函数的转发。
}""",
    "drawLight": """function () {

	// 绘制灯光/漆黑层效果。调用方式 core.plugin.drawLight(...)
	// 【参数说明】
	// name：必填，要绘制到的画布名；可以是一个系统画布，或者是个自定义画布；如果不存在则创建
	// color：可选，只能是一个0~1之间的数，为不透明度的值。不填则默认为0.9。
	// lights：可选，一个数组，定义了每个独立的灯光。
	//        其中每一项是三元组 [x,y,r] x和y分别为该灯光的横纵坐标，r为该灯光的半径。
	// lightDec：可选，0到1之间，光从多少百分比才开始衰减（在此范围内保持全亮），不设置默认为0。
	//        比如lightDec为0.5代表，每个灯光部分内圈50%的范围全亮，50%以后才开始快速衰减。
	// 【调用样例】
	// core.plugin.drawLight('curtain'); // 在curtain层绘制全图不透明度0.9，等价于更改画面色调为[0,0,0,0.9]。
	// core.plugin.drawLight('ui', 0.95, [[25,11,46]]); // 在ui层绘制全图不透明度0.95，其中在(25,11)点存在一个半径为46的灯光效果。
	// core.plugin.drawLight('test', 0.2, [[25,11,46,0.1]]); // 创建一个test图层，不透明度0.2，其中在(25,11)点存在一个半径为46的灯光效果，灯光中心不透明度0.1。
	// core.plugin.drawLight('test2', 0.9, [[25,11,46],[105,121,88],[301,221,106]]); // 创建test2图层，且存在三个灯光效果，分别是中心(25,11)半径46，中心(105,121)半径88，中心(301,221)半径106。
	// core.plugin.drawLight('xxx', 0.3, [[25,11,46],[105,121,88,0.2]], 0.4); // 存在两个灯光效果，它们在内圈40%范围内保持全亮，40%后才开始衰减。
	this.drawLight = function (name, color, lights, lightDec) {

		// 清空色调层；也可以修改成其它层比如animate/weather层，或者用自己创建的canvas
		var ctx = core.getContextByName(name);
		if (ctx == null) {
			if (typeof name == 'string')
				ctx = core.createCanvas(name, 0, 0, core.__PIXELS__, core.__PIXELS__, 98);
			else return;
		}

		ctx.mozImageSmoothingEnabled = false;
		ctx.webkitImageSmoothingEnabled = false;
		ctx.msImageSmoothingEnabled = false;
		ctx.imageSmoothingEnabled = false;

		core.clearMap(name);
		// 绘制色调层，默认不透明度
		if (color == null) color = 0.9;
		ctx.fillStyle = "rgba(0,0,0," + color + ")";
		ctx.fillRect(0, 0, ctx.canvas.width, ctx.canvas.height);

		lightDec = core.clamp(lightDec, 0, 1);

		// 绘制每个灯光效果
		ctx.globalCompositeOperation = 'destination-out';
		lights.forEach(function (light) {
			// 坐标，半径，中心不透明度
			var x = light[0],
				y = light[1],
				r = light[2];
			// 计算衰减距离
			var decDistance = parseInt(r * lightDec);
			// 正方形区域的直径和左上角坐标
			var grd = ctx.createRadialGradient(x, y, decDistance, x, y, r);
			grd.addColorStop(0, "rgba(0,0,0,1)");
			grd.addColorStop(1, "rgba(0,0,0,0)");
			ctx.beginPath();
			ctx.fillStyle = grd;
			ctx.arc(x, y, r, 0, 2 * Math.PI);
			ctx.fill();
		});
		ctx.globalCompositeOperation = 'source-over';
		// 可以在任何地方（如afterXXX或自定义脚本事件）调用函数，方法为  core.plugin.xxx();
	}
}""",
    "enemyLevel": """function () {
	// 此插件将提供怪物手册中的怪物境界显示
	// 使用此插件需要先给每个怪物定义境界，方法如下：
	// 点击怪物的【配置表格】，找到“【怪物】相关的表格配置”，然后在【名称】仿照增加境界定义：
	/*
	 "level": {
\t \t"_leaf": true,
\t \t"_type": "textarea",
\t \t"_string": true,
\t \t"_data": "境界"
	 },
	 */
	// 然后保存刷新，可以看到怪物的属性定义中出现了【境界】。再开启本插件即可。

	// 是否开启本插件，默认禁用；将此改成 true 将启用本插件。
	var __enable = false;
	if (!__enable) return;

	// 这里定义每个境界的显示颜色；可以写'red', '#RRGGBB' 或者[r,g,b,a]四元数组
	var levelToColors = {
		"萌新一阶": "red",
		"萌新二阶": "#FF0000",
		"萌新三阶": [255, 0, 0, 1],
	};

	// 复写 _drawBook_drawName
	var originDrawBook = core.ui._drawBook_drawName;
	core.ui._drawBook_drawName = function (index, enemy, top, left, width) {
		// 如果没有境界，则直接调用原始代码绘制
		if (!enemy.level) return originDrawBook.call(core.ui, index, enemy, top, left, width);
		// 存在境界，则额外进行绘制
		core.setTextAlign('ui', 'center');
		if (enemy.specialText.length == 0) {
			core.fillText('ui', enemy.name, left + width / 2,
				top + 27, '#DDDDDD', this._buildFont(17, true));
			core.fillText('ui', enemy.level, left + width / 2,
				top + 51, core.arrayToRGBA(levelToColors[enemy.level] || '#DDDDDD'), this._buildFont(14, true));
		} else {
			core.fillText('ui', enemy.name, left + width / 2,
				top + 20, '#DDDDDD', this._buildFont(17, true), width);
			switch (enemy.specialText.length) {
			case 1:
				core.fillText('ui', enemy.specialText[0], left + width / 2,
					top + 38, core.arrayToRGBA((enemy.specialColor || [])[0] || '#FF6A6A'),
					this._buildFont(14, true), width);
				break;
			case 2:
				// Step 1: 计算字体
				var text = enemy.specialText[0] + "  " + enemy.specialText[1];
				core.setFontForMaxWidth('ui', text, width, this._buildFont(14, true));
				// Step 2: 计算总宽度
				var totalWidth = core.calWidth('ui', text);
				var leftWidth = core.calWidth('ui', enemy.specialText[0]);
				var rightWidth = core.calWidth('ui', enemy.specialText[1]);
				// Step 3: 绘制
				core.fillText('ui', enemy.specialText[0], left + (width + leftWidth - totalWidth) / 2,
					top + 38, core.arrayToRGBA((enemy.specialColor || [])[0] || '#FF6A6A'));
				core.fillText('ui', enemy.specialText[1], left + (width + totalWidth - rightWidth) / 2,
					top + 38, core.arrayToRGBA((enemy.specialColor || [])[1] || '#FF6A6A'));
				break;
			default:
				core.fillText('ui', '多属性...', left + width / 2,
					top + 38, '#FF6A6A', this._buildFont(14, true), width);
			}
			core.fillText('ui', enemy.level, left + width / 2,
				top + 56, core.arrayToRGBA(levelToColors[enemy.level] || '#DDDDDD'), this._buildFont(14, true));
		}
	}

	// 也可以复写其他的属性颜色如怪物攻防等，具体参见下面的例子的注释部分
	core.ui._drawBook_drawRow1 = function (index, enemy, top, left, width, position) {
		// 绘制第一行
		core.setTextAlign('ui', 'left');
		var b13 = this._buildFont(13, true),
			f13 = this._buildFont(13, false);
		var col1 = left,
			col2 = left + width * 9 / 25,
			col3 = left + width * 17 / 25;
		core.fillText('ui', '生命', col1, position, '#DDDDDD', f13);
		core.fillText('ui', core.formatBigNumber(enemy.hp || 0), col1 + 30, position, /*'red' */ null, b13);
		core.fillText('ui', '攻击', col2, position, null, f13);
		core.fillText('ui', core.formatBigNumber(enemy.atk || 0), col2 + 30, position, /* '#FF0000' */ null, b13);
		core.fillText('ui', '防御', col3, position, null, f13);
		core.fillText('ui', core.formatBigNumber(enemy.def || 0), col3 + 30, position, /* [255, 0, 0, 1] */ null, b13);
	}


}""",
    "dynamicHp": """function () {
	// 此插件允许人物血量动态进行变化
	// 原作：Fux2（老黄鸡）

	// 是否开启本插件，默认禁用；将此改成 true 将启用本插件。
	var __enable = false;
	if (!__enable) return;

	var speed = 0.05; // 动态血量变化速度，越大越快。

	var _currentHp = null;
	var _lastStatus = null;
	var _check = function () {
		if (_lastStatus != core.status.hero) {
			_lastStatus = core.status.hero;
			_currentHp = core.status.hero.hp;
		}
	}

	core.registerAnimationFrame('dynamicHp', true, function () {
		_check();
		if (core.status.hero.hp != _currentHp) {
			var dis = (_currentHp - core.status.hero.hp) * speed;
			if (Math.abs(dis) < 2) {
				_currentHp = core.status.hero.hp;
			} else {
				_currentHp -= dis;
			}
			core.setStatusBarInnerHTML('hp', _currentHp);
		}
	});
}""",
}


class H5motaAdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        (self.project / "floors").mkdir(parents=True)
        self.write("data.js", """
            /* Template data */ var data_fixture = {
              main: {floorIds: ['F1', 'F2']},
              firstData: {
                title: '合成塔 // URL https://example.test /* text */',
                floorId: 'F1', // initial floor
                hero: {loc: {x: 0, y: 0}, hp: 20, atk: 3, def: 2, mdef: 1,
                       money: 1, exp: 2, items: {tools: {blueKey: 1}}},
                startText: ['Math.random() appears in dialogue only'],
              },
              values: {redGem: 1, redPotion: 4,},
            }; // trailing comment
        """)
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '守卫', hp: 4, atk: 3, def: 0, money: 9, exp: 4,
                    special: [1, 2, 4,]},
            boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},
        };""")
        self.write("items.js", """var items_fixture = {
            yellowKey: {cls: 'tools', name: '黄钥匙'},
            blueKey: {cls: 'tools', name: '蓝钥匙'},
            redGem: {cls: 'items', name: '红宝石',
                     itemEffect: 'core.status.hero.atk += core.values.redGem * core.status.thisMap.ratio'},
            redPotion: {cls: 'items', name: '红血瓶'},
        };""")
        self.write("maps.js", """var maps_fixture = {
            1: {cls: 'terrains', id: 'yellowWall'},
            21: {cls: 'items', id: 'yellowKey'},
            27: {cls: 'items', id: 'redPotion'},
            31: {cls: 'items', id: 'redGem'},
            81: {cls: 'animates', id: 'yellowDoor', trigger: 'openDoor',
                 doorInfo: {keys: {yellowKey: 1}}},
            87: {cls: 'terrains', id: 'upFloor', canPass: true},
            88: {cls: 'terrains', id: 'downFloor', canPass: true},
            101: {cls: 'npcs', id: 'moneyShop'},
            201: {cls: 'enemys', id: 'slime'},
            202: {cls: 'enemys', id: 'boss'},
        };""")
        self.write("floors/F1.js", """main.floors.F1 = {
            floorId: 'F1', width: 7, height: 2, ratio: 2,
            map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],
            events: {'5,1': [{type: 'choices', choices: [{
                text: '攻击+4', need: 'status:money >= 10', action: [
                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},
                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},
                ],
            }]}]},
            changeFloor: {'6,0': {floorId: ':next', stair: 'downFloor'}},
        };""")
        self.write("floors/F2.js", """main.floors['F2'] = {
            floorId: 'F2', width: 2, height: 1, map: [[88, 202]],
            changeFloor: {'0,0': {floorId: 'F1', loc: [6,0]}},
            afterBattle: {'1,0': ['胜利！', {type: 'win'}]},
        };""")
        self.write("events.js", "var events_fixture = {commonEvent: {}};")
        self.write("plugins.js", "var plugins_fixture = {init: function () { /* no-op */ },};")

    def write(self, name, source):
        (self.project / name).write_text(source, encoding="utf-8")

    def edit(self, name, old, new):
        source = (self.project / name).read_text(encoding="utf-8")
        self.assertIn(old, source)
        self.write(name, source.replace(old, new, 1))

    def assert_unsupported(self, reason):
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S2_gimmick_or_unsupported", audit)
        self.assertRegex(" ".join(audit["gimmick_reasons"]), reason)
        with self.assertRaisesRegex(UnsupportedTowerError, reason):
            load_h5mota(self.root)

    def test_screens_loads_solves_and_verifies(self):
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S1_classic_static", audit)
        self.assertEqual((audit["playable_maps"], audit["monsters_total"], audit["shops_count"]), (2, 2, 1))
        self.assertEqual((audit["keys_total"], audit["doors_total"], audit["gems_count"], audit["potions_count"]), (1, 1, 1, 1))
        self.assertTrue(audit["has_ending"])
        tower = load_h5mota(self.project)
        self.assertEqual(tower.initial.keys, (0, 1, 0, 0))
        self.assertEqual((tower.initial.gold, tower.initial.xp, tower.initial.ward), (1, 2, 1))
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        records = list(tower.replay(solution))
        final, counts, lowest = tower.verify_records(records)
        self.assertEqual(final, solution.state)
        self.assertEqual(counts, {"monster": 2, "stat": 1, "shop": 1})
        self.assertEqual((final.hp, final.attack, final.gold, final.xp, lowest), (10, 9, 0, 6, 10))
        self.assertIn("魔王", [event.name for event in tower.events])

    def test_linear_experience_shop_counter_uses_initial_flag(self):
        self.edit("data.js", "money: 1, exp: 2,", "money: 1, exp: 15, flags: {buys: 1},")
        self.edit("floors/F1.js", "status:money >= 10", "status:exp >= 3 + 2 * flag:buys")
        self.edit("floors/F1.js", "name: 'status:money', operator: '-=', value: '10'",
                  "name: 'status:exp', operator: '-=', value: '3+flag:buys*2'")
        self.edit("floors/F1.js", "{type: 'setValue', name: 'status:atk'",
                  "{type: 'setValue', name: 'flag:buys', operator: '+=', value: '1'},\n"
                  "{type: 'setValue', name: 'status:atk'")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S1_classic_static", audit)
        tower = load_h5mota(self.root)
        shop, = tower.shops
        self.assertEqual((shop.currency, shop.pricing), ("xp", ("linear", 3, 2)))
        self.assertEqual(shop.price(0, tower.initial.shop_counts), 5)
        next_state = tower.resolve_shop(tower.initial, 0, 0, tower.initial.at)
        self.assertEqual((next_state.xp, shop.price(0, next_state.shop_counts)), (10, 7))

    def test_explicit_objective_and_s0_without_a_shop(self):
        self.edit("floors/F1.js", "type: 'choices'", "type: 'comment'")
        self.edit("floors/F2.js", "{type: 'win'}", "{type: 'comment'}")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S0_pure_static", audit)
        self.assertFalse(audit["has_ending"])
        with self.assertRaisesRegex(UnsupportedTowerError, "objective"):
            load_h5mota(self.root)
        tower = load_h5mota(self.root, objective=("F1", 5, 0))
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        self.assertEqual(tower.verify_records(list(tower.replay(solution)))[0].at, tower.exit_at)

    def test_rejects_nonempty_plugin(self):
        self.write("plugins.js", "var plugins_fixture = {init: function () { core.setFlag('mode', 1); }};")
        self.assert_unsupported(r"plugins\.js")

    def test_accepts_official_plugin_versions_across_newlines_and_bom(self):
        # The second V2.8 drawLight fingerprint differs by one character in a comment.
        alternate = {
            **_V28_PLUGIN_BODIES,
            "drawLight": _V28_PLUGIN_BODIES["drawLight"].replace("，40%后", "，且40%后"),
        }
        for version, bodies in (
            ("2.10.3", _V210_PLUGIN_BODIES),
            ("2.8", _V28_PLUGIN_BODIES),
            ("2.8 alternate drawLight", alternate),
        ):
            entries = ",\n".join(f'"{name}": {body}' for name, body in bodies.items())
            script = f"/* prefix */ var plugins_fixture = {{ {entries}, spare: null }};"
            for newline in ("\n", "\r\n", "\r"):
                for encoding in ("utf-8", "utf-8-sig"):
                    with self.subTest(version=version, newline=newline, encoding=encoding):
                        path = self.project / "plugins.js"
                        path.write_bytes(script.replace("\n", newline).encode(encoding))
                        audit = screen_h5mota_project(self.root)
                        self.assertEqual(audit["tier"], "S1_classic_static", audit["gimmick_reasons"])

    def test_rejects_modified_reused_or_invoked_v28_plugin_body(self):
        body = _V28_PLUGIN_BODIES["dynamicHp"]
        for entry, reason in (
            (f"dynamicHp: {body.replace('0.05', '0.06')}", r"unrecognized body for plugin 'dynamicHp'"),
            (f"drawLight: {body}", r"unrecognized body for plugin 'drawLight'"),
            (f"dynamicHp: {body}()", r"parse_error:plugins\.js"),
        ):
            with self.subTest(reason=reason):
                self.write("plugins.js", f"var plugins_fixture = {{{entry}}};")
                self.assert_unsupported(reason)

    def test_rejects_unrecognized_plugin_keys_and_modified_approved_body(self):
        for body in (
            f"drawLight: {OFFICIAL_INIT}",
            f"init: {OFFICIAL_INIT.replace('this._afterLoadResources', 'core.getDamageInfo')}",
            "unknown: function () {}",
            "statusBar: function () { core.ui.updateStatusBar = function () {}; }",
            "override: function () { core.enemys.getDamageInfo = function () {}; }",
            "checkBlock: function () { return Math.random(); }",
        ):
            with self.subTest(body=body):
                self.write("plugins.js", f"var plugins_fixture = {{{body}}};")
                self.assert_unsupported(r"plugins\.js")

    def test_accepts_structural_pure_ui_init_and_viewport_resize_plugins(self):
        pure_ui_plugins = """var plugins_fixture = {
            "init": function () {
                console.log("pure-ui init");
                this._afterLoadResources = function () {
                    core.ui.statusBar.init();
                    core.domStyle.scale = 1;
                };
                core.utils.setStatusBarInnerHTML = function (name, value, css) {
                    if (!core.statusBar[name]) return;
                    if (typeof value == 'number') value = this.formatBigNumber(value);
                    var italic = /^[-a-zA-Z0-9'"]*$/.test(value);
                    var style = 'font-style: ' + (italic ? 'italic' : 'normal') + '; ';
                    if (css) style += css;
                    core.statusBar[name].innerHTML = "<span style='" + style + "'>" + value + "</span>";
                };
                core.enemys._getCurrentEnemys_sort = function (enemys) {
                    return enemys.sort(function (a, b) {
                        if (a.damage == b.damage) return a.experience - b.experience;
                        return a.damage - b.damage;
                    });
                };
            },
            "resizeTo13": function () {
                if (main.mode == 'editor') {
                    return;
                }
                core.__SIZE__ = 13;
                core.__PIXELS__ = core.__SIZE__ * 32;
                core.__HALF_SIZE__ = 6;
                core.actions.SIZE = core.__SIZE__;
                core.actions.LAST = core.__SIZE__ - 1;
                core.ui.PIXEL = core.__PIXELS__;
                core.ui.HPIXEL = core.__PIXELS__ / 2;
            }
        };"""
        self.write("plugins.js", pure_ui_plugins)
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S1_classic_static", audit["gimmick_reasons"])
        tower = load_h5mota(self.root)
        self.assertEqual(tower.metadata["engine"], "h5mota")

    def test_rejects_disguised_pure_ui_plugins_mutating_state_or_combat(self):
        disguised_cases = (
            (
                "statusBar_mutates_hero",
                "init: function () { core.utils.setStatusBarInnerHTML = function (n, v) { core.status.hero.hp += 10; }; }",
                r"nonstandard_gimmick:plugins\.js",
            ),
            (
                "statusBar_sets_flag",
                "init: function () { core.utils.setStatusBarInnerHTML = function (n, v) { core.setFlag('buff', 1); }; }",
                r"nonstandard_gimmick:plugins\.js",
            ),
            (
                "statusBar_template_literal",
                "init: function () { core.utils.setStatusBarInnerHTML = function (n, v) { core.statusBar[n].innerHTML = `${v}`; }; }",
                r"nonstandard_gimmick:plugins\.js",
            ),
            (
                "init_overrides_checkBlock",
                "init: function () { core.control.checkBlock = function () { core.status.hero.hp -= 1; }; }",
                r"custom_combat_formula:plugins\.js.*checkBlock",
            ),
            (
                "afterLoad_opens_shop",
                "init: function () { this._afterLoadResources = function () { core.openShop('s1'); }; }",
                r"nonstandard_gimmick:plugins\.js",
            ),
            (
                "sort_mutates_flag",
                "init: function () { core.enemys._getCurrentEnemys_sort = function (e) { core.setFlag('s', 1); return e; }; }",
                r"nonstandard_gimmick:plugins\.js",
            ),
            (
                "resize_mutates_hero",
                "resizeTo13: function () { core.__SIZE__ = 13; core.status.hero.atk = 999; }",
                r"nonstandard_gimmick:plugins\.js",
            ),
        )
        for label, entry, pattern in disguised_cases:
            with self.subTest(case=label):
                self.write("plugins.js", f"var plugins_fixture = {{{entry}}};")
                self.assert_unsupported(pattern)

    def test_rejects_plugins_outside_single_object_grammar(self):
        for script in (
            "",
            "var plugins_fixture = {init: null, 'init': null};",
            r"var plugins_fixture = {init: null, '\u0069nit': null};",
            "var plugins_fixture = {['init']: null};",
            "var plugins_fixture = {...source};",
            "var plugins_fixture = {__proto__: null};",
            "var plugins_fixture = {}; core.setFlag('x', 1);",
            "var plugins_fixture = {}; // comment\u2028core.setFlag('x', 1);",
        ):
            with self.subTest(script=script):
                self.write("plugins.js", script)
                self.assert_unsupported(r"parse_error:plugins\.js")

    def test_accepts_v28_default_functions_fingerprint(self):
        digest = "39db1e691274723cfbb76cb5af313451b5a93ca613be96395e57fa8ffdde3c75"
        self.assertIn(digest, _STANDARD_FUNCTIONS_SHA256)
        self.write("functions.js", "var functions_fixture = {enemys: {getDamageInfo: function () {}}};")
        with patch("mota.adapters.h5mota.functions_digest", return_value=digest):
            self.assertEqual(screen_h5mota_project(self.root)["tier"], "S1_classic_static")
            self.assertEqual(load_h5mota(self.root).metadata["engine"], "h5mota")

    def setup_open_shop(self, *, visited=False, quick=False, currency="money"):
        # The project has a shop entry. Stub its exact approved fingerprint offline.
        body = "function () { this.openShop = function () {}; }"
        plugin = len(body), sha256(body.encode()).hexdigest()
        patcher = patch.dict(_STANDARD_PLUGIN_BODIES, {"shop": (plugin,)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write("plugins.js", f"var plugins_fixture = {{shop: {body}}};")
        self.edit("data.js", "floorId: 'F1', // initial floor", """floorId: 'F1',
          shops: [{id: 'statShop', mustEnable: true, choices: [{
            text: '攻击+4', need: 'status:CURRENCY >= PRICE', action: [
              {type: 'setValue', name: 'status:CURRENCY', operator: '-=', value: 'PRICE'},
              {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},
            ],
          }]}],""".replace("CURRENCY", currency).replace("PRICE", "6" if currency == "exp" else "10"))
        if visited:
            self.edit("data.js", "money: 1, exp: 2,", "money: 1, exp: 2, flags: {__shops__: {statShop: {visited: true}}},")
        for floor in ("F1", "F2"):
            self.edit(f"floors/{floor}.js", "height:", f"canUseQuickShop: {str(quick).lower()}, height:")
        source = (self.project / "floors/F1.js").read_text(encoding="utf-8")
        start, end = source.index("events:"), source.index("changeFloor:")
        self.write("floors/F1.js", source[:start] + "events: {'5,1': [{type: 'openShop', id: 'statShop', open: true}]},\n" + source[end:])

    def test_open_shop_with_quick_shopping_disabled_solves_and_replays(self):
        self.setup_open_shop()
        tower = load_h5mota(self.root)
        shop, = tower.shops
        self.assertEqual((shop.remote, shop.at), (False, (1, 5, 1)))
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        final, counts, lowest = tower.verify_records(list(tower.replay(solution)))
        self.assertEqual((final.hp, counts["shop"], lowest), (10, 1, 10))

    def test_open_shop_already_enabled_is_one_remote_experience_shop(self):
        self.setup_open_shop(visited=True, quick=True, currency="exp")
        tower = load_h5mota(self.root)
        shop, = tower.shops
        self.assertEqual((shop.remote, shop.currency), (True, "xp"))
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        final, counts, _ = tower.verify_records(list(tower.replay(solution)))
        self.assertEqual((final.xp, counts["shop"]), (0, 1))

    def test_open_shop_dynamically_unlocks_quick_shopping_and_rejects_mixed_floor_permissions(self):
        self.setup_open_shop(quick=True)
        # Make F1 shop locked behind a monster or test pre-visit blocked in resolve_shop:
        tower = load_h5mota(self.root)
        shop, = tower.shops
        self.assertTrue(shop.remote)
        self.assertEqual(shop.unlock_at, (1, 5, 1))
        # Before touching (1, 5, 1), purchasing via quick shop is strictly illegal!
        self.assertIsNone(tower.resolve_shop(tower.initial, 0, 0, tower.initial.at))
        solution, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(solution)
        recs = tower.unpack_route(solution)
        final, counts, _ = tower.verify_records(recs, require_economy=True)
        self.assertEqual(counts["shop"], 1)
        unlock_step = next(i for i, r in enumerate(recs) if r["事件位置"] == (1, 5, 1) and r["类别"] == "talk")
        first_buy_step = next(i for i, r in enumerate(recs) if r["类别"] == "shop")
        self.assertLess(unlock_step, first_buy_step)

        self.edit("data.js", "money: 1, exp: 2,", "money: 1, exp: 2, flags: {__shops__: {statShop: {visited: true}}},")
        self.edit("floors/F2.js", "canUseQuickShop: true", "canUseQuickShop: false")
        self.assert_unsupported("availability varies by floor")

    def test_open_shop_rejects_key_trading_level_up_and_multiple_counters(self):
        self.setup_open_shop()
        data = (self.project / "data.js").read_text(encoding="utf-8")
        effect = "name: 'status:atk', operator: '+=', value: '4'"
        for name, new, reason in (
            ("keys", "name: 'item:yellowKey', operator: '-=', value: '1'", "item:yellowKey"),
            ("level", "name: 'status:lv', operator: '+=', value: '1'", "status:lv"),
            ("counters", "name: 'flag:one', operator: '+=', value: '1'}, "
             "{type: 'setValue', name: 'flag:two', operator: '+=', value: '1'", "flag:two"),
        ):
            with self.subTest(mode=name):
                self.write("data.js", data.replace(effect, new, 1))
                self.assert_unsupported(reason)

    def test_rejects_custom_combat_hook(self):
        self.write("functions.js", "var functions_fixture = {enemys: {getDamageInfo: function () { return 0; }}};")
        self.assert_unsupported("getDamageInfo")

    def test_accepts_standard_functions_but_rejects_a_changed_combat_formula(self):
        source = (
            "var functions_fixture = {\n"
            "  enemys: {getDamageInfo: function () { return {damage: 7}; }},\n"
            "  events: {changingFloor: function () { playMusic(Math.random()); }},\n"
            "};"
        )
        digest = sha256(source.encode("utf-8")).hexdigest()
        path = self.project / "functions.js"
        path.write_bytes((source.replace("\n", "\r\n") + "\r\n").encode("utf-8-sig"))
        with patch("mota.adapters.h5mota._STANDARD_FUNCTIONS_SHA256", {digest}):
            audit = screen_h5mota_project(self.root)
            self.assertEqual(audit["tier"], "S1_classic_static", audit)
            self.assertFalse(audit["has_combat_rng"])
            self.assertEqual(load_h5mota(self.root).metadata["engine"], "h5mota")
            self.edit("functions.js", "damage: 7", "damage: 0")
            self.assert_unsupported("getDamageInfo")

    def test_rejects_rng_in_event(self):
        self.edit("floors/F2.js", "{type: 'win'}", "{type: 'function', function: 'function(){ Math /* RNG */ . random(); }'}")
        self.assert_unsupported("rng")

    def test_rejects_dynamic_event_and_unsupported_monster_special(self):
        self.edit("floors/F2.js", "{type: 'win'}", "{type: 'hide'}")
        self.assert_unsupported("hide")
        self.edit("floors/F2.js", "{type: 'hide'}", "{type: 'win'}")
        self.edit("enemys.js", "[1, 2, 4,]", "[12]")
        self.assert_unsupported("special.*12")

    def test_rejects_nonempty_bg2map_and_fg2map_layers(self):
        self.edit("floors/F2.js", "map: [[88, 202]],", "map: [[88, 202]], bg2map: [[0, 0]], fg2map: [],")
        self.assertEqual(screen_h5mota_project(self.root)["tier"], "S1_classic_static")
        for layer in ("bg2map", "fg2map"):
            with self.subTest(layer=layer):
                old = f"{layer}: {('[[0, 0]]' if layer == 'bg2map' else '[]')}"
                new = f"{layer}: [[0, 1]]"
                self.edit("floors/F2.js", old, new)
                self.assert_unsupported(f"non-empty {layer} layer")
                self.edit("floors/F2.js", new, old)

    def test_wall_with_door_info_is_wall_and_zero_key_doors_pass(self):
        self.edit(
            "maps.js",
            "1: {cls: 'terrains', id: 'yellowWall'},",
            "1: {cls: 'animates', id: 'yellowWall', canBreak: true, doorInfo: {keys: {}}},\n"
            "86: {cls: 'animates', id: 'steelDoor', trigger: 'openDoor', doorInfo: {keys: {'steelKey:o': 0}}},\n"
            "105: {cls: 'animates', id: 'steelDoor2', trigger: 'openDoor', doorInfo: {keys: {}}},",
        )
        self.edit(
            "floors/F1.js",
            "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
            "map: [[0,21,81,31,27,201,87], [1,105,86,1,1,101,1]],",
        )
        tower = load_h5mota(self.root)
        self.assertEqual(tower.report_summary()["doors"], {"黄门": 1}) if hasattr(tower, "report_summary") else None
        self.assertIn((1, 1, 1), tower.cells)
        self.assertIn((1, 2, 1), tower.cells)
        self.assertNotIn((1, 0, 1), tower.cells)
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        final, _, _ = tower.verify_records(list(tower.replay(solution)))
        self.assertEqual(final, solution.state)

        self.edit(
            "maps.js",
            "doorInfo: {keys: {'steelKey:o': 0}}",
            "doorInfo: {keys: {'steelKey:o': 0}, afterOpenDoor: [{type: 'hide'}]}",
        )
        self.assert_unsupported("door afterOpenDoor")

    def test_custom_static_item_effect_works_and_dynamic_still_fails(self):
        self.edit(
            "items.js",
            "redPotion: {cls: 'items', name: '红血瓶'},",
            "redPotion: {cls: 'items', name: '红血瓶'},\n"
            "I332: {cls: 'items', name: '大血瓶', itemEffect: 'core.status.hero.hp += 20'},",
        )
        self.edit("maps.js", "27: {cls: 'items', id: 'redPotion'},", "27: {cls: 'items', id: 'I332'},")
        tower = load_h5mota(self.root)
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        final, _, _ = tower.verify_records(list(tower.replay(solution)))
        self.assertEqual(final.hp, 22)

        self.edit("items.js", "core.status.hero.hp += 20", "core.status.hero.hp += Math.random()")
        self.assert_unsupported("rng")

    def test_fly_item_allowed_only_for_symmetric_stairs_without_fly_point(self):
        self.edit("floors/F2.js", "loc: [6,0]", "stair: 'upFloor'")
        self.edit(
            "items.js",
            "blueKey: {cls: 'tools', name: '蓝钥匙'},",
            "blueKey: {cls: 'tools', name: '蓝钥匙'},\n"
            "fly: {cls: 'constants', name: '楼层传送器', useItemEffect: 'core.ui.drawFly(0);'},",
        )
        self.edit(
            "floors/F1.js",
            "events:",
            "firstArrive: [{type: 'setValue', name: 'item:book', value: '1'}, "
            "{type: 'setValue', name: 'item:fly', value: '1'}], events:",
        )
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S1_classic_static", audit)
        self.assertEqual(load_h5mota(self.root).metadata["engine"], "h5mota")

        self.edit("floors/F2.js", "floorId: 'F2',", "floorId: 'F2', flyPoint: [0, 0],")
        self.assert_unsupported("symmetric stairs")

        self.edit("floors/F2.js", "flyPoint: [0, 0],", "")
        self.edit("floors/F2.js", "stair: 'upFloor'", "loc: [0, 0]")
        self.assert_unsupported("symmetric stairs")

    def test_level_choose_accepts_canonical_default_and_static_bonuses(self):
        self.edit(
            "data.js",
            "main: {floorIds: ['F1', 'F2']},",
            "main: {floorIds: ['F1', 'F2'], levelChoose: ["
            "{title: '简单', action: [{type: 'setValue', name: 'status:hp', value: '100'}]},"
            "{title: '普通', action: []}"
            "]},",
        )
        self.assertEqual(screen_h5mota_project(self.root)["tier"], "S1_classic_static")
        self.edit("data.js", "{title: '普通', action: []}", "{title: '普通', action: [{type: 'hide'}]}")
        self.assert_unsupported("levelChoose")

    def test_v281_and_v29_functions_fingerprints_registered(self):
        for digest in (
            "925eea30a4a0dd0807a90745e9a2deb3d1378170f79d16b2b43094882235eead",
            "7ea52bf6b0c8eb5735e72b31ca23d2adec6b8d65db3ed921ab58b9d3be338c3a",
        ):
            self.assertIn(digest, _STANDARD_FUNCTIONS_SHA256)
        self.assertIn("flyHideFloors", _STANDARD_PLUGIN_BODIES)
        self.assertIn("itemCategory", _STANDARD_PLUGIN_BODIES)
        self.assertIn("startCanvas", _STANDARD_PLUGIN_BODIES)

    def test_book_ui_use_item_effect_and_difficulty_override(self):
        self.edit(
            "items.js",
            "yellowKey: {cls: 'tools', name: '黄钥匙'},",
            "yellowKey: {cls: 'tools', name: '黄钥匙'},\n"
            "book: {cls: 'constants', name: '怪物手册', useItemEffect: 'core.ui.drawBook(0);'},",
        )
        self.edit(
            "maps.js",
            "31: {cls: 'items', id: 'redGem'},",
            "31: {cls: 'items', id: 'redGem'},\n45: {cls: 'items', id: 'book'},",
        )
        self.edit(
            "floors/F1.js",
            "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
            "map: [[0,21,81,31,27,201,87], [45,1,1,1,1,101,1]],",
        )
        self.edit(
            "data.js",
            "main: {floorIds: ['F1', 'F2']},",
            "main: {floorIds: ['F1', 'F2'], levelChoose: ["
            "{title: '简单', name: 'Easy', action: [{type: 'setValue', name: 'status:hp', value: '55'}]},"
            "{title: '普通', name: 'Normal', action: []}"
            "]},",
        )
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S1_classic_static", audit)
        self.assertEqual(audit["difficulties"], ["Easy", "Normal"])
        tower = load_h5mota(self.root, difficulty="Easy")
        self.assertEqual(tower.initial.hp, 55)
        self.assertEqual(tower.metadata["difficulty"], "Easy")
        with self.assertRaisesRegex(UnsupportedTowerError, "unknown difficulty"):
            load_h5mota(self.root, difficulty="UnknownMode")
        self.edit("items.js", "core.ui.drawBook(0);", "core.status.hero.hp += 999;")
        self.assert_unsupported("custom useItemEffect on 'book'")

    def test_special_7_8_9_traits_and_legacy_v28_fallback(self):
        # Test modern fields: breakArmor(7), counterAttack(8), purify(9) + first(1).
        self.edit(
            "data.js",
            "values: {redGem: 1, redPotion: 4,},",
            "values: {redGem: 1, redPotion: 4, breakArmor: 0.5, counterAttack: 0.5, purify: 2},",
        )
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '反破兽', hp: 7, atk: 2, def: 1, money: 9, exp: 4,
                    special: [1, 7, 8], breakArmor: 1.0},
            boss: {name: '净魔', hp: 6, atk: 9, def: 7, special: [9]},
        };""")
        # slime with hero atk=5 (after +2 gem), def=2, ward=1, mdef=1:
        # strike = 4 -> hero_turns = (7-1)//4 + 1 = 2, hits_taken = 1 + first(1) = 2 -> phys 0.
        # breakArmor=1.0 -> int(2*1.0)=2; counterAttack=0.5 (values) -> int(5*0.5)=2 * hero_turns(2) = 4.
        # total extra = 6 - ward(1) = 5 loss -> hp 20+8-5 = 23 before boss!
        # boss with atk=9, def=2, ward=1: phys=(3-1)*(9-2)=14, purify=2 -> int(1*2)=2 -> 14+2-1=15! 23-15=8 HP!
        tower = load_h5mota(self.root)
        slime_ev = next(e for e in tower.events if e.name == "反破兽")
        self.assertEqual(tower.battle_loss(slime_ev.value, 5, 2, 1), 5)
        solution, _ = solve_tower(tower, seconds=1, width=80)
        self.assertIsNotNone(solution)
        final, _, _ = tower.verify_records(list(tower.replay(solution)))
        self.assertEqual(final.hp, 8)

        # Verify v2.8 field fallback (defValue / atkValue / n) when functions.js matches v2.8 hash.
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '旧破兽', hp: 7, atk: 2, def: 1, money: 9, exp: 4,
                    special: [7, 8, 9], defValue: 1.0, atkValue: 0.4, n: 3},
            boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},
        };""")
        self.write("functions.js", "var f = {enemys: {}};")
        v28 = "39db1e691274723cfbb76cb5af313451b5a93ca613be96395e57fa8ffdde3c75"
        with patch("mota.adapters.h5mota.functions_digest", return_value=v28):
            t_v28 = load_h5mota(self.root)
        e_v28 = next(e for e in t_v28.events if e.name == "旧破兽")
        # atk=5, def=2, ward=1: turns=2, hits_taken=1 -> phys 0; break=2, purge=3, counter=int(5*0.4)*2=4 -> 2+3+4-1=8
        self.assertEqual(t_v28.battle_loss(e_v28.value, 5, 2, 1), 8)

        # Reject missing breakArmor ratio when neither enemy nor values defines it.
        self.edit("data.js", "breakArmor: 0.5,", "")
        self.edit("enemys.js", "defValue: 1.0,", "")
        with patch("mota.adapters.h5mota.functions_digest", return_value=v28):
            with self.assertRaisesRegex(UnsupportedTowerError, "breakArmor"):
                load_h5mota(self.root)

    def test_plugins_accepts_undefined_empty_slot(self):
        self.write("plugins.js", "var plugins_fixture = {init: undefined, drawLight: null};")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S1_classic_static", audit)
        self.assertEqual(load_h5mota(self.root).metadata["engine"], "h5mota")

    def test_open_shop_declared_key_buying_solves_and_verifies(self):
        self.setup_open_shop()
        self.edit("data.js", "money: 1, exp: 2,", "money: 20, exp: 2,")
        self.edit(
            "data.js",
            "name: 'status:atk', operator: '+=', value: '4'",
            "name: 'item:yellowKey', operator: '+=', value: '1'",
        )
        self.edit("floors/F1.js", "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
                  "map: [[0,0,81,31,27,201,87], [101,1,1,1,1,1,1]],")
        self.edit("floors/F1.js", "events: {'5,1':", "events: {'0,1':")
        self.edit("enemys.js", "hp: 4, atk: 3,", "hp: 2, atk: 1,")
        self.edit("enemys.js", "boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},",
                  "boss: {name: '魔王', hp: 2, atk: 2, def: 0, special: 0},")
        tower = load_h5mota(self.root)
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, counts, _ = tower.verify_records(list(tower.replay(sol)), require_economy=True)
        self.assertGreaterEqual(counts["shop"], 1)
        self.assertLessEqual(fin.gold, 20)

    def test_passive_self_hiding_npc_and_dominated_joke_choices(self):
        self.edit("items.js", "redPotion: {cls: 'items', name: '红血瓶'},",
                  "redPotion: {cls: 'items', name: '红血瓶'},\n"
                  "book: {cls: 'constants', name: '怪物手册', useItemEffect: 'core.ui.drawBook(0);'},")
        self.edit("maps.js", "101: {cls: 'npcs', id: 'moneyShop'},",
                  "101: {cls: 'npcs', id: 'moneyShop'},\n121: {cls: 'npcs', id: 'man'},")
        self.edit("floors/F1.js", "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
                  "map: [[0,121,81,31,27,201,87], [1,21,1,121,1,101,1]],")
        self.edit("floors/F1.js", "events: {",
                  "events: {\n"
                  "'1,0': ['提示文本', {type: 'hide', remove: true}, {type: 'setValue', name: 'item:book', value: '1'}],\n"
                  "'3,1': [{type: 'choices', text: '测试', choices: [\n"
                  "  {text: '自损', action: [{type: 'setValue', name: 'status:hp', operator: '-=', value: '900'}]},\n"
                  "  {text: '跳过', action: []},\n"
                  "]}, {type: 'hide', remove: true}],\n")
        # Make (3,1) reachable on a 2-row map: put (1,1) as corridor & wait (1,1)=yellowKey -> (1,0)=man -> open door (2,0)
        tower = load_h5mota(self.root)
        self.assertIn((1, 1, 0), tower.cells)
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, _, _ = tower.verify_records(list(tower.replay(sol)))
        self.assertEqual(fin.hp, 10)

    def test_classic_items_vs_equips_slot_semantics(self):
        # 1) cls='items' ignores residual `equip` field and applies `itemEffect` additively.
        self.edit("data.js", "values: {redGem: 1, redPotion: 4,},",
                  "values: {redGem: 1, redPotion: 4,},\n  flags: {equipboxButton: false},")
        self.edit("items.js", "redGem: {cls: 'items', name: '红宝石',\n"
                  "                     itemEffect: 'core.status.hero.atk += core.values.redGem * core.status.thisMap.ratio'},",
                  "sword1: {cls: 'items', name: '铁剑', equip: {type: 0, value: {atk: 1}},\n"
                  "itemEffect: 'core.status.hero.atk += 2; core.status.hero.def += 1'},\n"
                  "sword2: {cls: 'items', name: '银剑', equip: {type: 0, value: {atk: 3}},\n"
                  "itemEffect: 'core.status.hero.atk += 3'},\n"
                  "redGem: {cls: 'items', name: '红宝石',\n"
                  "                     itemEffect: 'core.status.hero.atk += core.values.redGem * core.status.thisMap.ratio'},")
        self.edit("maps.js", "31: {cls: 'items', id: 'redGem'},",
                  "31: {cls: 'items', id: 'sword1'},\n32: {cls: 'items', id: 'sword2'},")
        self.edit("floors/F1.js", "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
                  "map: [[0,21,81,31,32,201,87], [1,1,1,1,1,101,1]],")
        tower = load_h5mota(self.root)
        self.assertFalse(tower.uses_equip_state)
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, _, _ = tower.verify_records(list(tower.replay(sol)), require_economy=True)
        # Base atk=7, def=2 + sword1(+2,+1) + sword2(+3) => (12, 3)
        self.assertEqual((fin.attack, fin.defense), (12, 3))

        # 2) cls='equips' NEVER executes itemEffect even when equipboxButton=false;
        #    it uses single-slot replacement via equip.value.
        self.edit("items.js",
                  "sword1: {cls: 'items', name: '铁剑', equip: {type: 0, value: {atk: 1}},\n"
                  "itemEffect: 'core.status.hero.atk += 2; core.status.hero.def += 1'},\n"
                  "sword2: {cls: 'items', name: '银剑', equip: {type: 0, value: {atk: 3}},\n"
                  "itemEffect: 'core.status.hero.atk += 3'},",
                  "sword1: {cls: 'equips', name: '铁剑', equip: {type: 0, value: {atk: 2}, percentage: {}},\n"
                  "itemEffect: 'core.status.hero.atk += 50'},\n"
                  "sword2: {cls: 'equips', name: '银剑', equip: {type: 0, value: {atk: 3, def: 1}, percentage: {}},\n"
                  "itemEffect: 'core.status.hero.atk += 99'},")
        for btn_val in ("false", "true"):
            self.edit("data.js", "flags: {equipboxButton: false}," if btn_val == "true" else "flags: {equipboxButton: false},",
                      f"flags: {{equipboxButton: {btn_val}}},")
            tower_eq = load_h5mota(self.root)
            self.assertTrue(tower_eq.uses_equip_state)
            sol_eq, _ = solve_tower(tower_eq, seconds=2, width=80)
            self.assertIsNotNone(sol_eq)
            fin_eq, _, _ = tower_eq.verify_records(list(tower_eq.replay(sol_eq)), require_economy=True)
            # Slot 0 replaces sword1(+2 atk) with sword2(+3 atk, +1 def) => base(7,2) + (3,1) = (10,3), NOT +50/+99
            self.assertEqual((fin_eq.attack, fin_eq.defense), (10, 3))

        # 3) Percentage equips are Fail-Closed rejected.
        self.edit("items.js", "percentage: {}", "percentage: {atk: 10}")
        self.assert_unsupported("percentage equip")

    def test_conditional_steel_key_and_steel_door(self):
        # Baseline 4-key tower stays 4-tuple.
        base_tower = load_h5mota(self.root)
        self.assertEqual(len(base_tower.initial.keys), 4)

        self.edit("items.js", "blueKey: {cls: 'tools', name: '蓝钥匙'},",
                  "blueKey: {cls: 'tools', name: '蓝钥匙'},\nsteelKey: {cls: 'tools', name: '铁门钥匙'},")
        self.edit("maps.js", "81: {cls: 'animates', id: 'yellowDoor', trigger: 'openDoor',\n"
                  "                 doorInfo: {keys: {yellowKey: 1}}},",
                  "25: {cls: 'items', id: 'steelKey'},\n"
                  "81: {cls: 'animates', id: 'steelDoor', trigger: 'openDoor', name: '铁门',\n"
                  "                 doorInfo: {keys: {steelKey: 1}}},")
        self.edit("floors/F1.js", "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
                  "map: [[0,25,81,31,27,201,87], [1,1,1,1,1,101,1]],")
        tower = load_h5mota(self.root)
        self.assertEqual(len(tower.initial.keys), 5)
        self.assertEqual(tower.key_names[4], "铁")
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, _, _ = tower.verify_records(list(tower.replay(sol)))
        self.assertEqual(len(fin.keys), 5)

    def test_special_door_sentry_kill_counter_gate(self):
        self.edit("maps.js", "88: {cls: 'terrains', id: 'downFloor', canPass: true},",
                  "85: {cls: 'animates', id: 'specialDoor', trigger: 'openDoor', "
                  "doorInfo: {keys: {specialKey: 1}}, name: '机关门'},\n"
                  "88: {cls: 'terrains', id: 'downFloor', canPass: true},")
        self.edit("enemys.js", "slime: {name: '守卫', hp: 4, atk: 3, def: 0, money: 9, exp: 4,",
                  "guard: {name: '门卫', hp: 1, atk: 1, def: 0, special: 0},\n"
                  "slime: {name: '守卫', hp: 4, atk: 3, def: 0, money: 9, exp: 4,")
        self.edit("maps.js", "202: {cls: 'enemys', id: 'boss'},",
                  "202: {cls: 'enemys', id: 'boss'},\n203: {cls: 'enemys', id: 'guard'},")
        self.edit("floors/F1.js", "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
                  "map: [[0,21,81,31,27,85,87], [203,203,1,201,1,101,1]],")
        self.edit("floors/F1.js", "changeFloor: {'6,0': {floorId: ':next', stair: 'downFloor'}},",
                  "afterBattle: {\n"
                  "  '0,1': [{type: 'setValue', name: 'flag:gate', operator: '+=', value: '1'}, "
                  "{type: 'if', condition: '(flag:gate===2)', true: [{type: 'openDoor', loc: [5, 0]}], false: []}],\n"
                  "  '1,1': [{type: 'setValue', name: 'flag:gate', operator: '+=', value: '1'}, "
                  "{type: 'if', condition: '(flag:gate===2)', true: [{type: 'openDoor', loc: [5, 0]}], false: []}],\n"
                  "},\n"
                  "changeFloor: {'6,0': {floorId: ':next', stair: 'downFloor'}},")
        tower = load_h5mota(self.root)
        self.assertEqual(tower.gate_at, (1, 5, 0))
        self.assertEqual(len(tower.sentry_events), 2)
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, _, _ = tower.verify_records(list(tower.replay(sol)))
        self.assertEqual(fin.at, tower.exit_at)

    def test_cross_unlocks_invincible_special_20_enemy(self):
        self.edit("items.js", "redPotion: {cls: 'items', name: '红血瓶'},",
                  "redPotion: {cls: 'items', name: '红血瓶'},\ncross: {cls: 'constants', name: '十字架'},")
        self.edit("maps.js", "31: {cls: 'items', id: 'redGem'},",
                  "31: {cls: 'items', id: 'redGem'},\n55: {cls: 'items', id: 'cross'},")
        self.edit("enemys.js", "boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},",
                  "boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: [20]},")
        self.edit("floors/F1.js", "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
                  "map: [[0,21,81,31,27,201,87], [55,1,1,1,1,101,1]],")
        tower = load_h5mota(self.root)
        boss_idx = tower.event_at[tower.boss_at]
        self.assertIn(boss_idx, tower.event_prereqs)
        # Cannot defeat special=[20] boss without picking up cross first.
        self.assertIsNone(tower.resolve(tower.initial, boss_idx, (2, 0, 0)))
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, _, _ = tower.verify_records(list(tower.replay(sol)))
        self.assertEqual(fin.at, tower.exit_at)

    def test_auto_quick_shop_must_enable_false_and_skips_unreachable_zero_xp_shop(self):
        body = "function () { this.openShop = function () {}; }"
        plugin = len(body), sha256(body.encode()).hexdigest()
        with patch.dict(_STANDARD_PLUGIN_BODIES, {"shop": (plugin,)}):
            self.write("plugins.js", f"var plugins_fixture = {{shop: {body}}};")
            self.write("enemys.js", """var enemys_fixture = {
                slime: {name: '守卫', hp: 4, atk: 3, def: 0, money: 9, exp: 0, special: [1, 2, 4]},
                boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0, exp: 0},
            };""")
            self.edit("data.js", "money: 1, exp: 2,", "money: 1, exp: 0,")
            self.edit(
                "data.js",
                "floorId: 'F1', // initial floor",
                "floorId: 'F1',\n"
                "  shops: [\n"
                "    {id: 'goldShop', mustEnable: false, choices: [{text: '攻+4', need: 'status:money >= 10', "
                "action: [{type: 'setValue', name: 'status:money', operator: '-=', value: '10'}, "
                "{type: 'setValue', name: 'status:atk', operator: '+=', value: '4'}]}]},\n"
                "    {id: 'deadXpShop', mustEnable: false, choices: [{text: '升级', need: 'status:exp >= 100', "
                "action: [{type: 'setValue', name: 'status:exp', operator: '-=', value: '100'}, "
                "{type: 'setValue', name: 'status:lv', operator: '+=', value: '1'}]}]},\n"
                "  ],",
            )
            source = (self.project / "floors/F1.js").read_text(encoding="utf-8")
            start, end = source.index("events:"), source.index("changeFloor:")
            self.write("floors/F1.js", source[:start] + "events: {'5,1': [{type: 'openShop', id: 'goldShop', open: true}]},\n" + source[end:])
            tower = load_h5mota(self.root)
            self.assertEqual(len(tower.shops), 1)
            self.assertTrue(tower.shops[0].remote)
            sol, _ = solve_tower(tower, seconds=2, width=80)
            self.assertIsNotNone(sol)
            fin, counts, _ = tower.verify_records(list(tower.replay(sol)), require_economy=True)
            self.assertEqual(counts["shop"], 1)
            self.assertEqual(fin.hp, 10)

    def test_special_22_fixed_damage_bypasses_ward_and_verifies(self):
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '固伤怪', hp: 10, atk: 5, def: 0, money: 0, exp: 0, special: [22], damage: 7},
            boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0, exp: 0},
        };""")
        self.edit("data.js", "atk: 3, def: 2, mdef: 1,", "atk: 10, def: 0, mdef: 50,")
        tower = load_h5mota(self.root)
        slime = next(e for e in tower.events if e.kind == "monster" and e.display_name == "固伤怪")
        self.assertEqual(slime.value[9], (0.0, 0.0, 0, 0.0, 7))
        # Physical dmg 0 after 50 mdef; fixed 7 bypasses mdef.
        self.assertEqual(tower.battle_loss(slime.value, 10, 0, 50), 7)
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, _, _ = tower.verify_records(list(tower.replay(sol)), require_economy=True)
        self.assertEqual(fin.at, tower.exit_at)

    def test_level_choose_set_enemy_and_lava_damage_zero(self):
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '守卫', hp: 4, atk: 99, def: 0, money: 9, exp: 4, special: [2, 22], damage: 3},
            boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},
        };""")
        self.edit("maps.js", "31: {cls: 'items', id: 'redGem'},",
                  "31: {cls: 'items', id: 'redGem'},\n11: {cls: 'animates', id: 'lavaNet', canPass: true, trigger: 'null'},")
        self.edit("floors/F1.js", "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
                  "map: [[0,11,81,31,27,201,87], [21,1,1,1,1,101,1]],")
        self.edit(
            "data.js",
            "main: {floorIds: ['F1', 'F2']},",
            "main: {floorIds: ['F1', 'F2'], levelChoose: ["
            "{title: '简单', name: 'Easy', action: ['提示', "
            "{type: 'setEnemy', id: 'slime', name: 'atk', value: '5'}, "
            "{type: 'setEnemy', id: 'slime', name: 'special', value: '[22]'}, "
            "{type: 'setGlobalValue', name: 'lavaDamage', value: 0}]},"
            "{title: '普通', name: 'Normal', action: []}"
            "]},",
        )
        # Default/Normal keeps lavaNet hazardous (100 dmg on (1, 1, 0), lethal at 20 HP).
        normal_tower = load_h5mota(self.root)
        self.assertEqual(normal_tower.cell_hazards.get((1, 1, 0)), (100, ()))
        sol_norm, _ = solve_tower(normal_tower, seconds=1, width=60)
        self.assertIsNone(sol_norm)
        # Easy disables lavaNet and applies slime overrides cleanly.
        tower = load_h5mota(self.root, difficulty="Easy")
        self.assertEqual(tower.cell_hazards, {})
        self.assertIn((1, 1, 0), tower.cells)
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, _, _ = tower.verify_records(list(tower.replay(sol)), require_economy=True)
        self.assertEqual(fin.at, tower.exit_at)

    def test_vampire_special_non_additive_and_additive(self):
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '吸血怪', hp: 10, atk: 1, def: 0, money: 1, exp: 0, special: [11], vampire: 0.25},
            boss: {name: '魔王', hp: 5, atk: 5, def: 4, special: 0},
        };""")
        self.edit("floors/F1.js", "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
                  "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,0,1]],")
        self.edit("floors/F1.js", "events: {'5,1': [{type: 'choices', choices: [{\n"
                  "                text: '攻击+4', need: 'status:money >= 10', action: [\n"
                  "                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},\n"
                  "                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},\n"
                  "                ],\n"
                  "            }]}]},", "events: {},")
        tower = load_h5mota(self.root)
        slime = next(e for e in tower.events if e.kind == "monster" and e.display_name == "吸血怪")
        self.assertEqual(slime.value[9], (0.0, 0.0, 0, 0.0, 0, 0.25))
        # Physical dmg 0 (hero def=10 >= atk=1), vampire drains floor(100 * 0.25) = 25.
        self.assertEqual(tower.battle_loss(slime.value, 10, 10, 0, hero_hp=100), 25)
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        fin, _, _ = tower.verify_records(tower.unpack_route(sol), require_economy=True)
        self.assertEqual(fin.at, tower.exit_at)

        # Additive vampire (add: true): drained HP is also added to enemy HP before combat turns.
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '吸血怪', hp: 10, atk: 12, def: 0, money: 1, exp: 0, special: [11], vampire: 0.25, add: true},
            boss: {name: '魔王', hp: 5, atk: 5, def: 4, special: 0},
        };""")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,", "hp: 200, atk: 10, def: 10, mdef: 0,")
        tower_add = load_h5mota(self.root)
        slime_add = next(e for e in tower_add.events if e.kind == "monster" and e.display_name == "吸血怪")
        self.assertEqual(slime_add.value[9], (0.0, 0.0, 0, 0.0, 0, 0.25, 1))
        # hero_hp=100 -> vamp=25, eff_hp=35, strike=10 -> 4 hero turns -> 3 hits * (12-10)=6 + 25 = 31.
        self.assertEqual(tower_add.battle_loss(slime_add.value, 10, 10, 0, hero_hp=100), 31)
        from mota.rust_core import HAS_RUST_CORE, RustTowerBridge
        from mota.static_solver import TowerAnalysis
        if HAS_RUST_CORE:
            slime_idx = next(i for i, e in enumerate(tower_add.events) if e.kind == "monster" and e.display_name == "吸血怪")
            bridge = RustTowerBridge.from_analysis(tower_add, TowerAnalysis(tower_add))
            self.assertEqual(bridge.battle_loss(slime_idx, 10, 10, 0, hero_hp=100), 31)
        sol_add, _ = solve_tower(tower_add, seconds=2, width=80)
        self.assertIsNotNone(sol_add)
        fin_add, _, _ = tower_add.verify_records(tower_add.unpack_route(sol_add), require_economy=True)
        self.assertEqual(fin_add.at, tower_add.exit_at)

    def test_fixed_shop_telemetry_level_and_guarded_key_sell(self):
        body = "function () { this.openShop = function () {}; }"
        plugin = len(body), sha256(body.encode()).hexdigest()
        patcher = patch.dict(_STANDARD_PLUGIN_BODIES, {"shop": (plugin,)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write("plugins.js", f"var plugins_fixture = {{shop: {body}}};")
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '守卫', hp: 4, atk: 3, def: 0, money: 0, exp: 4, special: [1, 2, 4,]},
            boss: {name: '魔王', hp: 6, atk: 9, def: 10, special: 0},
        };""")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,\n                       money: 1, exp: 2,",
                  "hp: 200, atk: 3, def: 2, mdef: 1, money: 3, exp: 2,")
        self.edit(
            "data.js",
            "firstData: {",
            "firstData: {\n                shops: [{id: 'sellShop', text: 'sell', mustEnable: true, choices: [{"
            "text: '卖黄钥匙(7G)', need: 'true', action: [{type: 'if', condition: '(item:yellowKey >= 1)', "
            "true: [{type: 'setValue', name: 'item:yellowKey', operator: '-=', value: '1'}, "
            "{type: 'setValue', name: 'status:money', operator: '+=', value: '7'}, "
            "{type: 'setValue', name: 'flag:sell_y', operator: '+=', value: '1'}], "
            "false: ['无钥匙']}"
            "]}]}],",
        )
        self.edit("maps.js", "101: {cls: 'npcs', id: 'moneyShop'},",
                  "101: {cls: 'npcs', id: 'moneyShop'},\n102: {cls: 'npcs', id: 'sellNPC'},")
        self.edit(
            "floors/F1.js",
            "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
            "map: [[0,21,31,31,27,201,87], [1,0,0,102,0,101,1]],",
        )
        self.edit(
            "floors/F1.js",
            "action: [\n                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},\n                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},\n                ],",
            "action: [\n                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},\n"
            "                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},\n"
            "                    {type: 'setValue', name: 'status:lv', operator: '+=', value: '1'},\n"
            "                    {type: 'setValue', name: 'flag:buy_cnt', operator: '+=', value: '1'},\n                ],",
        )
        self.edit(
            "floors/F1.js",
            "height: 2,",
            "canUseQuickShop: false, height: 2,",
        )
        self.edit("floors/F2.js", "height: 1,", "canUseQuickShop: false, height: 1,")
        self.edit(
            "floors/F1.js",
            "}]}]},",
            "}]}], '3,1': [{type: 'openShop', id: 'sellShop', open: true}]},",
        )
        tower = load_h5mota(self.root)
        self.assertEqual(len(tower.shops), 2)
        sell_shop = next(s for s in tower.shops if s.options[0].cost < 0)
        self.assertEqual((sell_shop.options[0].cost, sell_shop.options[0].keys), (-7, ((0, -1),)))
        sol, _ = solve_tower(tower, seconds=3, width=100)
        self.assertIsNotNone(sol)
        fin, counts, min_hp = tower.verify_records(tower.unpack_route(sol), require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertGreaterEqual(counts["shop"], 2)
        self.assertEqual(fin.at, tower.exit_at)

    def test_self_hiding_npc_scale_trade_and_tile_event(self):
        # Corridor blocked by self-hiding key fairy, guarded trade NPC, tile.event gem, and boss requiring delayed scale.
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,\n                       money: 1, exp: 2,",
                  "hp: 100, atk: 3, def: 2, mdef: 1, money: 10, exp: 2,")
        self.edit("enemys.js", "boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},",
                  "boss: {name: '魔王', hp: 50, atk: 5, def: 13, special: 0},")
        self.edit("items.js", "blueKey: {cls: 'tools', name: '蓝钥匙'},",
                  "blueKey: {cls: 'tools', name: '蓝钥匙'},\n"
                  "cross: {cls: 'constants', name: '十字架'},\n"
                  "feather: {cls: 'items', name: '小飞羽', itemEffect: 'core.status.hero.atk += 2; core.status.hero.def += 2'},")
        self.edit("maps.js", "101: {cls: 'npcs', id: 'moneyShop'},",
                  "101: {cls: 'npcs', id: 'scaleNpc'},\n"
                  "102: {cls: 'npcs', id: 'fairy'},\n"
                  "103: {cls: 'npcs', id: 'tradeNpc'},\n"
                  "104: {cls: 'terrains', id: 'tileGem', canPass: true, event: ["
                  "{type: 'function', function: 'function(){ core.status.hero.atk += 2; }'}, {type: 'hide'}]},\n"
                  "22: {cls: 'items', id: 'cross'},")
        self.edit(
            "floors/F1.js",
            "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
            "map: [[0,102,81,31,104,201,87], [22,0,103,0,0,101,1]],",
        )
        self.edit(
            "floors/F1.js",
            "events: {'5,1': [{type: 'choices', choices: [{\n"
            "                text: '攻击+4', need: 'status:money >= 10', action: [\n"
            "                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},\n"
            "                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},\n"
            "                ],\n"
            "            }]}]},",
            "events: {\n"
            "  '1,0': [{type: 'hide'}, {type: 'setValue', name: 'item:yellowKey', operator: '+=', value: '1'}],\n"
            "  '2,1': [{type: 'if', condition: '(status:money < 10)', true: ['缺钱'], false: ["
            "{type: 'setValue', name: 'status:money', operator: '-=', value: '10'},"
            "{type: 'setValue', name: 'item:feather', operator: '+=', value: '1'},"
            "{type: 'hide'}]}],\n"
            "  '5,1': [{type: 'if', condition: 'item:cross', true: ["
            "{type: 'setValue', name: 'status:atk', value: 'status:atk*2'},"
            "{type: 'setValue', name: 'status:def', value: 'status:def*2'},"
            "{type: 'setValue', name: 'item:cross', value: '0'}, {type: 'hide'}], false: []}],\n"
            "},",
        )
        tower = load_h5mota(self.root)
        # Self-hiding NPC at (1, 1, 0) must be walkable so corridor opens.
        self.assertIn((1, 1, 0), tower.cells)
        kinds = {e.kind for e in tower.events}
        self.assertTrue({"scale", "trade", "stat", "key"}.issubset(kinds))
        sol, _ = solve_tower(tower, seconds=5, width=100)
        self.assertIsNotNone(sol)
        fin, _, min_hp = tower.verify_records(tower.unpack_route(sol), require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertEqual(fin.at, tower.exit_at)

    def test_gated_portal_special_door_and_enemy_mutation(self):
        # F1 -> F2 upFloor disabled until fairy talked; specialDoor on F2 hidden by fairy; slime mutates boss.
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,", "hp: 200, atk: 12, def: 12, mdef: 1,")
        self.edit("enemys.js", "boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},",
                  "boss: {name: '魔王', hp: 20, atk: 5, def: 18, special: 0},")
        self.edit(
            "maps.js",
            "87: {cls: 'terrains', id: 'upFloor', canPass: true},",
            "85: {cls: 'animates', id: 'specialDoor', trigger: 'openDoor', doorInfo: {keys: {specialKey: 1}}},\n"
            "87: {cls: 'terrains', id: 'upFloor', canPass: false, trigger: 'changeFloor'},\n"
            "102: {cls: 'npcs', id: 'fairy'},",
        )
        self.edit(
            "floors/F1.js",
            "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
            "map: [[0,102,21,81,31,201,87], [1,1,1,1,1,0,1]],\n"
            "afterBattle: {'5,0': [{type: 'function', function: \"function(){ core.setEnemy('boss', 'def', 5); }\"}]},",
        )
        self.edit(
            "floors/F1.js",
            "events: {'5,1': [{type: 'choices', choices: [{\n"
            "                text: '攻击+4', need: 'status:money >= 10', action: [\n"
            "                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},\n"
            "                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},\n"
            "                ],\n"
            "            }]}]},",
            "events: {'1,0': [{type: 'show', loc: [[6, 0]], floorId: 'F1'}, "
            "{type: 'hide', loc: [[1, 0]], floorId: 'F2'}, {type: 'hide'}], "
            "'6,0': {enable: false, data: []}},",
        )
        self.write("floors/F2.js", """main.floors['F2'] = {
            floorId: 'F2', width: 3, height: 1, map: [[88, 85, 202]],
            changeFloor: {'0,0': {floorId: 'F1', loc: [6, 0]}},
            afterBattle: {'2,0': ['胜利！', {type: 'win'}]},
        };""")
        tower = load_h5mota(self.root)
        self.assertIn((1, 6, 0), tower.cell_prereqs)
        self.assertIn((2, 1, 0), tower.cell_prereqs)
        self.assertTrue(tower.enemy_mutations)
        sol, _ = solve_tower(tower, seconds=5, width=100)
        self.assertIsNotNone(sol)
        fin, _, min_hp = tower.verify_records(tower.unpack_route(sol), require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertEqual(fin.at, tower.exit_at)

    def test_fly_excluded_postwin_flypoint_and_terminal_remote_floors(self):
        body = "function () { this.openShop = function () {}; }"
        plugin = len(body), sha256(body.encode()).hexdigest()
        patcher = patch.dict(_STANDARD_PLUGIN_BODIES, {"shop": (plugin,)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write("plugins.js", f"var plugins_fixture = {{shop: {body}}};")
        self.edit("data.js", "floorIds: ['F1', 'F2']", "floorIds: ['F1', 'F2', 'F3']")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,\n                       money: 1, exp: 2,",
                  "hp: 100, atk: 5, def: 5, mdef: 1, money: 10, exp: 2,")
        self.edit(
            "data.js",
            "firstData: {",
            "firstData: {\n                shops: [{id: 'moneyShop', text: 'shop', mustEnable: false, choices: [{"
            "text: '攻击+4', need: 'status:money >= 10', action: ["
            "{type: 'setValue', name: 'status:money', operator: '-=', value: '10'},"
            "{type: 'setValue', name: 'status:atk', operator: '+=', value: '4'}"
            "]}]}],",
        )
        self.edit(
            "items.js",
            "blueKey: {cls: 'tools', name: '蓝钥匙'},",
            "blueKey: {cls: 'tools', name: '蓝钥匙'},\n"
            "fly: {cls: 'constants', name: '楼层传送器', useItemEffect: 'core.ui.drawFly(0);'},",
        )
        self.edit("floors/F1.js", "stair: 'downFloor'", "loc: [0, 0]")
        self.edit(
            "floors/F1.js",
            "events: {'5,1': [{type: 'choices', choices: [{\n"
            "                text: '攻击+4', need: 'status:money >= 10', action: [\n"
            "                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},\n"
            "                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},\n"
            "                ],\n"
            "            }]}]},",
            "canUseQuickShop: true, firstArrive: [{type: 'setValue', name: 'item:fly', value: '1'}], "
            "events: {'5,1': [{type: 'openShop', id: 'moneyShop', open: true}]},",
        )
        self.write("floors/F2.js", """main.floors['F2'] = {
            floorId: 'F2', width: 3, height: 1, map: [[88, 202, 1]],
            canFlyTo: false, canUseQuickShop: false,
            changeFloor: {'0,0': {floorId: 'F1', loc: [6, 0]}, '2,0': {floorId: 'F3', loc: [1, 0]}},
            afterBattle: {'1,0': [
                {type: 'if', condition: '(flag:22 == 0)', true: [{type: 'win', reason: '21F'}]},
                {type: 'setBlock', number: 'upFloor', loc: [[2, 0]]},
            ]},
        };""")
        self.write("floors/F3.js", """main.floors['F3'] = {
            floorId: 'F3', width: 2, height: 1, map: [[88, 0]], flyPoint: [0, 0],
            changeFloor: {'0,0': {floorId: 'F2', loc: [1, 0]}},
        };""")
        tower = load_h5mota(self.root)
        self.assertEqual(tower.shops[0].remote, True)
        self.assertEqual(tower.shops[0].remote_floors, frozenset({1}))
        sol, _ = solve_tower(tower, seconds=3, width=80)
        self.assertIsNotNone(sol)
        fin, _, min_hp = tower.verify_records(tower.unpack_route(sol), require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertEqual(fin.at, tower.exit_at)

    def test_terminal_oneway_key_liquidation_hp_scale_not_deferred_and_max_ad(self):
        from mota.ir import EventIR, IRState, ShopIR, ShopOption, StaticTowerIR
        from mota.static_solver import TowerAnalysis, _ad_scale_mask

        # F1 has shops (remote on F1 only), optional door + 2 yellow keys, HP-only scale, ATK/DEF scale,
        # one-way jump (1,6,0)->(2,0,0) to 0-shop/0-door terminal F2 with weak boss.
        cells = {(1, x, 0) for x in range(7)} | {(1, 0, 1), (1, 0, 2), (2, 0, 0), (2, 1, 0), (2, 2, 0)}
        events = [
            EventIR(1, (1, 1, 0), "door", 0, "OptYellowDoor"),
            EventIR(2, (1, 2, 0), "stat", (2, 1), "OptGem"),
            EventIR(3, (1, 3, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "HpPotionScale"),
            EventIR(4, (1, 4, 0), "scale", (1, 1, 2, 1, 2, 1, 1, 1), "CrossScale"),
            EventIR(5, (1, 5, 0), "monster", (20, 4, 2, 0, 0, False, 1, 0, 20), "GateGuard"),
            EventIR(6, (2, 1, 0), "monster", (20, 4, 2, 0, 0, False, 1, 0, 0), "FinalBoss"),
            EventIR(7, (2, 2, 0), "goal", 1, "Win"),
        ]
        shops = (
            ShopIR(
                100, (1, 0, 1), "GoldShop", "gold", ("fixed", 10, 0), -1,
                (
                    ShopOption("HP+200", 10, hp=200),
                    ShopOption("ATK+5", 10, attack=5),
                    ShopOption("DEF+5", 10, defense=5),
                ),
                remote=True, remote_floors=frozenset({1}),
            ),
            ShopIR(
                101, (1, 0, 2), "KeySell", "gold", ("fixed", -10, 0), -1,
                (ShopOption("SellY", -10, keys=((0, -1),)),),
                remote=True, remote_floors=frozenset({1}),
            ),
        )
        init = IRState((1, 0, 0), 100, 10, 10, 0, 0, 0, (2, 0, 0, 0), 0, gold=20)
        ir = StaticTowerIR(
            "terminal_oneway_scale_modes", cells, {(1, 6, 0): (2, 0, 0)},
            events, init, (2, 2, 0), (2, 2, 0), shops=shops, objective="reach_goal",
        )
        an = TowerAnalysis(ir)
        ad_mask = _ad_scale_mask(ir, an)
        self.assertEqual(ad_mask, 1 << 3)  # CrossScale only, NOT HpPotionScale (1 << 2)

        sol_hp, meta_hp = solve_tower(ir, seconds=3.0, width=80, score_mode="hp")
        self.assertIsNotNone(sol_hp)
        fin_hp, _, min_hp = ir.verify_records(ir.unpack_route(sol_hp), require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertEqual(fin_hp.keys[:3], (0, 0, 0))
        self.assertEqual(meta_hp["score_mode"], "hp")

        sol_ad, meta_ad = solve_tower(ir, seconds=3.0, width=80, score_mode="max_ad")
        self.assertIsNotNone(sol_ad)
        fin_ad, _, min_ad = ir.verify_records(ir.unpack_route(sol_ad), require_economy=True)
        self.assertGreaterEqual(min_ad, 1)
        self.assertEqual(fin_ad.keys[:3], (0, 0, 0))
        self.assertGreater(fin_ad.attack + fin_ad.defense, fin_hp.attack + fin_hp.defense)
        self.assertGreater(fin_hp.hp, fin_ad.hp)
        self.assertEqual(meta_ad["best_ad"], fin_ad.attack + fin_ad.defense)

    def test_max_ad_zero_hp_buy_suppresses_disguised_lvup(self):
        cells = {(1, x, 0) for x in range(5)}
        events = [
            EventIR(1, (1, 2, 0), "monster", (50, 10, 5, 0, 0, False, 1, 0, 0), "Slime"),
            EventIR(2, (1, 4, 0), "goal", 1, "Exit"),
        ]
        shops = (
            ShopIR(
                1,
                (1, 0, 0),
                "XP Elder",
                "xp",
                ("fixed", 90, 0),
                -1,
                (
                    ShopOption("Lv3 (+3000HP/+20A/+20D)", 270, hp=3000, attack=20, defense=20),
                    ShopOption("+17 ATK (90)", 90, attack=17),
                    ShopOption("+17 DEF (90)", 90, defense=17),
                    ShopOption("+500 HP (50)", 50, hp=500),
                ),
                remote=True,
            ),
        )
        init = IRState((1, 0, 0), 100, 20, 20, 0, 270, 0, (0, 0, 0, 0), 0, gold=0, shop_counts=())
        tower = StaticTowerIR(
            "syn_max_ad_disguised_hp",
            cells,
            {},
            events,
            init,
            (1, 4, 0),
            (1, 4, 0),
            objective="reach_goal",
            shops=shops,
        )
        sol, meta = solve_tower(tower, seconds=5.0, width=60, score_mode="max_ad")
        self.assertIsNotNone(sol)
        records = tower.unpack_route(sol)
        fin, _, _ = tower.verify_records(records, require_economy=True)
        self.assertGreaterEqual(fin.attack + fin.defense, 91)
        self.assertEqual(meta["best_ad"], fin.attack + fin.defense)
        shop_recs = [r for r in records if r["类别"] == "shop"]
        self.assertTrue(all("Lv3" not in r["事件"] and "HP" not in r["事件"] for r in shop_recs))

    def test_max_ad_emergency_hp_fallback_solves_mandatory_hp(self):
        cells = {(1, x, 0) for x in range(4)}
        events = [
            EventIR(1, (1, 2, 0), "monster", (100, 500, 0, 0, 0, True, 1, 0, 0), "MagGuard"),
            EventIR(2, (1, 3, 0), "goal", 1, "Exit"),
        ]
        shops = (
            ShopIR(
                1,
                (1, 0, 0),
                "Rescue Shop",
                "gold",
                ("fixed", 100, 0),
                -1,
                (
                    ShopOption("+1000 HP", 100, hp=1000),
                    ShopOption("+1 ATK", 100, attack=1),
                ),
                remote=True,
            ),
        )
        init = IRState((1, 0, 0), 100, 50, 0, 0, 0, 0, (0, 0, 0, 0), 0, gold=100, shop_counts=())
        tower = StaticTowerIR(
            "syn_max_ad_hp_fallback",
            cells,
            {},
            events,
            init,
            (1, 3, 0),
            (1, 3, 0),
            objective="reach_goal",
            shops=shops,
        )
        sol, meta = solve_tower(tower, seconds=5.0, width=60, score_mode="max_ad")
        self.assertIsNotNone(sol)
        records = tower.unpack_route(sol)
        fin, _, _ = tower.verify_records(records, require_economy=True)
        self.assertGreater(fin.hp, 0)
        self.assertTrue(any(r["run"] == "max_ad_hp_fallback" for r in meta["runs"]))

    def test_postwin_bypass_specialdoor_changefloor_getblock_unseal_and_chokepoint_portal(self):
        self.edit("data.js", "floorIds: ['F1', 'F2']", "floorIds: ['F1', 'F2', 'F3', 'F4']")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,", "hp: 100, atk: 10, def: 8, mdef: 1,")
        self.edit(
            "enemys.js",
            "boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},",
            "boss: {name: '魔王', hp: 6, atk: 9, def: 7, special: 0},\n"
            "sealedBoss: {name: '魔龙', hp: 99999, atk: 9999, def: 999, special: 0},\n"
            "weakBoss: {name: '血影', hp: 10, atk: 3, def: 0, special: 0},",
        )
        self.edit(
            "items.js",
            "blueKey: {cls: 'tools', name: '蓝钥匙'},",
            "blueKey: {cls: 'tools', name: '蓝钥匙'},\n"
            "cross: {cls: 'constants', name: '十字架'},\n"
            "skill1: {cls: 'items', name: '灵杖'},",
        )
        self.edit(
            "maps.js",
            "21: {cls: 'items', id: 'yellowKey'},",
            "21: {cls: 'items', id: 'yellowKey'},\n"
            "22: {cls: 'items', id: 'skill1'},\n"
            "23: {cls: 'items', id: 'cross'},",
        )
        self.edit(
            "maps.js",
            "81: {cls: 'animates', id: 'yellowDoor', trigger: 'openDoor',\n"
            "                 doorInfo: {keys: {yellowKey: 1}}},",
            "81: {cls: 'animates', id: 'yellowDoor', trigger: 'openDoor',\n"
            "                 doorInfo: {keys: {yellowKey: 1}}},\n"
            "            85: {cls: 'animates', id: 'specialDoor', trigger: 'openDoor'},",
        )
        self.edit(
            "maps.js",
            "101: {cls: 'npcs', id: 'moneyShop'},",
            "101: {cls: 'npcs', id: 'moneyShop'},\n"
            "            102: {cls: 'npcs', id: 'lockNpc'},\n"
            "            103: {cls: 'npcs', id: 'scaleNpc'},\n"
            "            104: {cls: 'npcs', id: 'unsealNpc'},",
        )
        self.edit(
            "maps.js",
            "202: {cls: 'enemys', id: 'boss'},",
            "202: {cls: 'enemys', id: 'boss'},\n"
            "            203: {cls: 'enemys', id: 'sealedBoss'},\n"
            "            204: {cls: 'enemys', id: 'weakBoss'},",
        )
        self.edit(
            "floors/F1.js",
            "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
            "map: [[0,21,81,31,27,201,87], [102,103,23,0,1,101,1]],",
        )
        self.edit(
            "floors/F1.js",
            "events: {'5,1': [{type: 'choices', choices: [{\n"
            "                text: '攻击+4', need: 'status:money >= 10', action: [\n"
            "                    {type: 'setValue', name: 'status:money', operator: '-=', value: '10'},\n"
            "                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},\n"
            "                ],\n"
            "            }]}]},",
            "events: {\n"
            "  '0,1': [{type: 'if', condition: \"core.getBlockCls(0,1)=='npcs'\", true: ["
            "{type: 'hide'}, {type: 'setValue', name: 'flag:16', value: '1'}], false: []}],\n"
            "  '1,1': [{type: 'if', condition: 'flag:16 == 1', true: ["
            "{type: 'setValue', name: 'flag:22', value: '1'}], false: [{type: 'if', condition: 'item:cross', true: ["
            "{type: 'setValue', name: 'status:atk', value: 'status:atk*2'},"
            "{type: 'setValue', name: 'item:cross', value: '0'}, {type: 'hide'}], false: []}]}],\n"
            "  '5,1': [{type: 'choices', choices: [{"
            "text: '攻击+4', need: 'status:money >= 10', action: ["
            "{type: 'setValue', name: 'status:money', operator: '-=', value: '10'},"
            "{type: 'setValue', name: 'status:atk', operator: '+=', value: '4'}"
            "]}]}]},",
        )
        self.write("floors/F2.js", """main.floors['F2'] = {
            floorId: 'F2', width: 3, height: 1, map: [[88, 202, 1]],
            changeFloor: {'0,0': {floorId: 'F1', loc: [6, 0]}, '2,0': {floorId: 'F3', loc: [0, 0]}},
            afterBattle: {'1,0': [
                {type: 'if', condition: '(flag:22 == 0)', true: [{type: 'win', reason: '2F'}]},
                {type: 'setBlock', number: 'upFloor', loc: [[2, 0]]},
            ]},
        };""")
        self.write("floors/F3.js", """main.floors['F3'] = {
            floorId: 'F3', width: 5, height: 2, map: [[88, 201, 22, 0, 85], [1, 1, 1, 104, 1]],
            changeFloor: {'0,0': {floorId: 'F2', loc: [2, 0]}, '4,0': {floorId: 'F4', loc: [0, 0]}},
            events: {
                '3,0': [
                    {type: 'if', condition: '(core.getBlock(2,0))', true: [], false: [
                        {type: 'setBlock', number: 'weakBoss', loc: [[1, 0]], floorId: 'F4'},
                    ]},
                    {type: 'hide'},
                ],
                '3,1': [
                    {type: 'if', condition: '(core.getBlock(2,0))', true: [], false: [
                        {type: 'setBlock', number: 'weakBoss', loc: [[1, 0]], floorId: 'F4'},
                    ]},
                ],
            },
        };""")
        self.write("floors/F4.js", """main.floors['F4'] = {
            floorId: 'F4', width: 2, height: 1, map: [[88, 203]],
            changeFloor: {'0,0': {floorId: 'F3', loc: [1, 0]}},
            afterBattle: {'1,0': ['真结局!', {type: 'win'}]},
        };""")
        base_tower = load_h5mota(self.root, objective="auto")
        self.assertEqual(base_tower.exit_at, (2, 1, 0))

        true_tower = load_h5mota(self.root, objective=("F4", 1, 0))
        self.assertEqual(true_tower.exit_at, (4, 1, 0))
        self.assertIn((3, 4, 0), true_tower.portals)
        self.assertTrue(true_tower.enemy_mutations)
        sol, _ = solve_tower(true_tower, seconds=5.0, width=60)
        self.assertIsNotNone(sol)
        fin, _, min_hp = true_tower.verify_records(true_tower.unpack_route(sol), require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertEqual(fin.at, (4, 1, 0))

    def test_must_enable_false_shop_requires_visit_before_key_sale_and_oracle_blocks_early_use(self):
        body = "function () { this.openShop = function () {}; }"
        plugin = len(body), sha256(body.encode()).hexdigest()
        patcher = patch.dict(_STANDARD_PLUGIN_BODIES, {"shop": (plugin,)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write("plugins.js", f"var plugins_fixture = {{shop: {body}}};")
        # F1 has a blue key, an expensive 35G stat shop, and a boss requiring +4 ATK.
        # F2 (behind a yellow door on F1) hosts `keyShop2` with `mustEnable: false` selling blue keys for 35G.
        # Unreferenced preview-only shop `ghostShop` (mustEnable: false, no openShop) must not be purchasable.
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,\n                       money: 1, exp: 2,",
                  "hp: 50, atk: 6, def: 2, mdef: 0, money: 0, exp: 0,")
        self.edit(
            "data.js",
            "firstData: {",
            "firstData: {\n  shops: ["
            "{id: 'keyShop2', textInList: '出售钥匙', mustEnable: false, disablePreview: true, choices: [{"
            "text: '卖出一把蓝钥匙（35）', need: 'true', action: [{type: 'if', condition: '(item:blueKey >= 1)', "
            "true: [{type: 'setValue', name: 'item:blueKey', operator: '-=', value: '1'}, "
            "{type: 'setValue', name: 'status:money', operator: '+=', value: '35'}], false: ['无蓝钥匙']}]}]},"
            "{id: 'ghostShop', textInList: '仅预览不可买', mustEnable: false, choices: [{"
            "text: '白送攻', need: 'status:money >= 0', action: ["
            "{type: 'setValue', name: 'status:money', operator: '-=', value: '0'}, "
            "{type: 'setValue', name: 'status:atk', operator: '+=', value: '99'}]}]}"
            "],",
        )
        self.edit("maps.js", "21: {cls: 'items', id: 'yellowKey'},",
                  "21: {cls: 'items', id: 'yellowKey'},\n22: {cls: 'items', id: 'blueKey'},\n102: {cls: 'npcs', id: 'trader'},")
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '守卫', hp: 10, atk: 4, def: 1, money: 0, exp: 0, special: 0},
            boss: {name: '魔王', hp: 20, atk: 9, def: 8, special: 0},
        };""")
        self.write("floors/F1.js", """main.floors['F1'] = {
            floorId: 'F1', canUseQuickShop: true, width: 7, height: 2,
            map: [[0, 22, 21, 81, 87, 202, 1], [1, 101, 1, 1, 1, 1, 1]],
            changeFloor: {'4,0': {floorId: 'F2', loc: [0, 0]}},
            events: {'1,1': [{type: 'choices', choices: [{
                text: '攻击+4(35G)', need: 'status:money >= 35', action: [
                    {type: 'setValue', name: 'status:money', operator: '-=', value: '35'},
                    {type: 'setValue', name: 'status:atk', operator: '+=', value: '4'},
                ],
            }]}]},
            afterBattle: {'5,0': [{type: 'win'}]},
        };""")
        self.write("floors/F2.js", """main.floors['F2'] = {
            floorId: 'F2', canUseQuickShop: true, width: 3, height: 2,
            map: [[88, 0, 1], [1, 102, 1]],
            changeFloor: {'0,0': {floorId: 'F1', loc: [4, 0]}},
            events: {'1,1': [{type: 'openShop', id: 'keyShop2', open: true}]},
        };""")
        tower = load_h5mota(self.root)
        # Unreferenced preview-only ghostShop is excluded; only F1 local shop + F2 gated keyShop2 exist.
        self.assertEqual([s.name for s in tower.shops], ["商店", "出售钥匙"])
        sell_idx = 1
        self.assertEqual(tower.shops[sell_idx].unlock_at, (2, 1, 1))
        # Cannot sell blue key before visiting F2 (2, 1, 1), even if holding a blue key:
        state_with_bkey = tower.resolve(tower.initial, tower.event_at[(1, 1, 0)], (1, 0, 0))
        self.assertGreaterEqual(state_with_bkey.keys[1], 1)
        self.assertIsNone(tower.resolve_shop(state_with_bkey, sell_idx, 0, state_with_bkey.at))

        sol, _ = solve_tower(tower, seconds=5.0, width=100)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, _ = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.at, (1, 5, 0))
        unlock_step = next(i for i, r in enumerate(recs) if r["事件位置"] == (2, 1, 1) and r["类别"] == "talk")
        sell_step = next(i for i, r in enumerate(recs) if r["类别"] == "shop" and r["事件"] == "出售钥匙")
        self.assertLess(unlock_step, sell_step)
        # Forged replay attempting to sell before unlock_step is rejected by Replay Oracle
        forged = [recs[0], dict(recs[sell_step], 起格=recs[0]["结算落点"], 步行=[])]
        with self.assertRaisesRegex(ValueError, "locked quick shop"):
            tower.verify_records(forged, require_economy=True)

    def test_v26_array_level_choose_null_autoevent_and_fly_level_choose(self):
        # 1) Legacy v2.6 [title, name] levelChoose + editor-deleted all-null autoEvent succeed
        self.edit(
            "data.js",
            "main: {floorIds: ['F1', 'F2']},",
            "main: {floorIds: ['F1', 'F2'], levelChoose: [['简单', 'Easy'], ['普通', 'Normal']]},",
        )
        self.edit(
            "floors/F1.js",
            "changeFloor: {'6,0': {floorId: ':next', stair: 'downFloor'}},",
            "autoEvent: {'1,0': {'0': null, '1': null}},\n            changeFloor: {'6,0': {floorId: ':next', stair: 'downFloor'}},",
        )
        tower = load_h5mota(self.root)
        self.assertIsNotNone(tower)

        # Non-null autoEvent must still be strictly rejected
        self.edit(
            "floors/F1.js",
            "autoEvent: {'1,0': {'0': null, '1': null}},",
            "autoEvent: {'1,0': {'0': {condition: 'true', data: []}}},",
        )
        with self.assertRaisesRegex(Exception, "auto, or parallel events"):
            load_h5mota(self.root)
        self.edit(
            "floors/F1.js",
            "autoEvent: {'1,0': {'0': {condition: 'true', data: []}}},",
            "autoEvent: {'1,0': {'0': null, '1': null}},",
        )

        # 2) levelChoose granting item:fly + comment works on symmetric floors and enforces fly symmetry
        self.edit(
            "items.js",
            "yellowKey: {cls: 'tools', name: '黄钥匙'},",
            "yellowKey: {cls: 'tools', name: '黄钥匙'},\n            fly: {cls: 'constants', name: '楼层传送器'},",
        )
        self.edit(
            "data.js",
            "levelChoose: [['简单', 'Easy'], ['普通', 'Normal']]",
            "levelChoose: ["
            "{title: '隐蔽', name: 'Looming', action: ["
            "{type: 'setValue', name: 'item:fly', value: '1'}, "
            "{type: 'comment', text: 'note'}]}, "
            "{title: '萦绕', name: 'Haunting', action: []}"
            "]",
        )
        t_default = load_h5mota(self.root)
        t_looming = load_h5mota(self.root, difficulty="Looming")
        self.assertEqual(t_default.initial.hp, t_looming.initial.hp)

    def test_s2_lavanet_zone_bomb_afterbattle_warp_and_oracle(self):
        # Configure legacy v2.6 items wrapper + single-target bomb + special 15 zone + lavaNet + afterBattle changeFloor
        self.write("items.js", """var items_fixture = {
            items: {
                yellowKey: {cls: 'tools', name: '黄钥匙'},
                redJewel: {cls: 'items', name: '红宝石'},
                blueGem: {cls: 'items', name: '蓝宝石'},
                redPotion: {cls: 'items', name: '红血瓶'},
                bomb: {cls: 'tools', name: '炸弹'},
            },
            itemEffect: {
                redJewel: "core.status.hero.atk += core.values.redJewel * ratio",
                blueGem: "core.status.hero.def += core.values.blueGem",
                redPotion: "core.status.hero.hp += core.values.redPotion",
            },
            useItemEffect: {},
        };""")
        self.edit("data.js", "hp: 20,", "hp: 120,")
        self.edit("data.js", "redGem: 1,", "redGem: 1, redJewel: 5, lavaDamage: 25,")
        self.write("enemys.js", """var enemys_fixture = {
            wizard: {name: '领域法师', hp: 500, atk: 999, def: 99, money: 50, exp: 10, special: [15], zone: 40, value: 40, range: 1},
            guard: {name: '传送守卫', hp: 10, atk: 4, def: 0, money: 5, exp: 0, special: 0, notBomb: true},
            boss: {name: '魔王', hp: 10, atk: 4, def: 0, special: 0, notBomb: true},
        };""")
        self.edit(
            "maps.js",
            "31: {cls: 'items', id: 'redGem'},",
            "31: {cls: 'items', id: 'redJewel'},\n"
            "11: {cls: 'animates', id: 'lavaNet', canPass: true, trigger: 'null'},\n"
            "41: {cls: 'items', id: 'bomb'},\n"
            "204: {cls: 'enemys', id: 'wizard'},\n"
            "203: {cls: 'enemys', id: 'guard'},\n"
            "299: {cls: 'enemys', id: 'boss'},",
        )
        # F1: (0,0) start -> (1,0) bomb -> (2,0) zone tile (40 dmg) -> (3,0) wizard (bombable!) -> (4,0) lavaNet (25 dmg; wizard zone extinguished!) -> (5,0) guard (warps to F2 (2,0) adjacent to boss (3,0)!)
        self.write("floors/F1.js", """main.floors.F1 = {
            floorId: 'F1', title: '1F', name: '1', width: 7, height: 2,
            map: [[0, 41, 0, 204, 11, 203, 1], [31, 1, 1, 1, 1, 1, 1]],
            events: {},
            afterBattle: {
                '5,0': [{type: 'changeFloor', floorId: 'F2', loc: [2, 0]}],
            },
            changeFloor: {},
        };""")
        self.write("floors/F2.js", """main.floors.F2 = {
            floorId: 'F2', title: '2F', name: '2', width: 4, height: 1,
            map: [[1, 1, 0, 299]],
            events: {}, afterBattle: {'3,0': [{type: 'win'}]}, changeFloor: {},
        };""")
        tower = load_h5mota(self.root)
        self.assertIn((1, 4, 0), tower.cell_hazards)
        self.assertIn((1, 2, 0), tower.cell_hazards)
        sol, _ = solve_tower(tower, seconds=3, width=60)
        self.assertIsNotNone(sol)
        records = tower.unpack_route(sol)
        fin, counts, _ = tower.verify_records(records, require_economy=True)
        self.assertEqual(fin.at, tower.exit_at)
        self.assertEqual(counts.get("use_bomb"), 1)
        # Bomb gives 0 gold/xp; initial 1 + guard 5 = 6 gold; walk losses = 40 (zone (2,0)) + 25 (lavaNet (4,0) after bombing wizard extinguishes zone) = 65
        self.assertEqual(fin.gold, 6)
        self.assertEqual(sum(r.get("步行伤害", 0) for r in records), 65)

        # Forged replay 1: bombing a notBomb monster must be rejected by verify_records
        bad_bomb = [dict(r) for r in records]
        for r in bad_bomb:
            if r["类别"] == "monster":
                r["类别"] = "use_bomb"
                r["花费"] = 1
                r["货币"] = "bomb"
                break
        with self.assertRaisesRegex(ValueError, "invalid bomb input"):
            tower.verify_records(bad_bomb, require_economy=True)

        # Forged replay 2: lethal hazard walk must be rejected by verify_records
        d_left = next(d for p, d in tower.neighbors[(1, 2, 0)] if p == (1, 1, 0))
        d_right = next(d for p, d in tower.neighbors[(1, 1, 0)] if p == (1, 2, 0))
        bad_walk = [dict(r) for r in records]
        for idx_r, r in enumerate(bad_walk):
            if r.get("步行伤害", 0) == 40:
                extra = [
                    {"方向": d_left, "踏入": (1, 1, 0), "抵达": (1, 1, 0)},
                    {"方向": d_right, "踏入": (1, 2, 0), "抵达": (1, 2, 0)},
                ]
                bad_walk[idx_r] = dict(r, 步行=list(r["步行"]) + extra * 2)
                break
        with self.assertRaisesRegex(ValueError, "lethal hazard walk"):
            tower.verify_records(bad_walk, require_economy=True)

    def test_s2_one_way_arrows_v26_vs_v27_cannotmove_and_bgmap_validation(self):
        self.edit("data.js", "floorIds: ['F1', 'F2']", "floorIds: ['F1']")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,", "hp: 100, atk: 10, def: 5, mdef: 0,")
        self.edit(
            "maps.js",
            "31: {cls: 'items', id: 'redGem'},",
            "31: {cls: 'items', id: 'redGem'},\n"
            "164: {cls: 'terrains', id: 'arrowRight', canPass: true, cannotOut: ['up', 'down', 'left'], cannotIn: ['right']},\n"
            "305: {cls: 'terrains', id: 'grass', canPass: true},",
        )
        self.write("floors/F1.js", """main.floors.F1 = {
            floorId: 'F1', title: '1F', name: '1', width: 4, height: 2,
            bgmap: [[305, 0, 0, 0], [0, 305, 0, 0]],
            map: [[0, 164, 0, 202], [31, 0, 27, 1]],
            cannotMove: {'1,1': ['right']},
            cannotMoveIn: {'0,1': ['right']},
            events: {},
            afterBattle: {'3,0': [{type: 'win'}]},
            changeFloor: {},
        };""")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S2_spatial_or_tool_static", audit)
        self.assertTrue(any(r.startswith("oneWay=") for r in audit["reasons"]), audit)

        tower = load_h5mota(self.root)
        self.assertIn(((1, 1, 0), "右"), tower.neighbors[(1, 0, 0)])
        self.assertNotIn(((1, 1, 0), "左"), tower.neighbors[(1, 2, 0)])
        self.assertNotIn(((1, 0, 0), "左"), tower.neighbors[(1, 1, 0)])
        self.assertNotIn(((1, 1, 1), "下"), tower.neighbors[(1, 1, 0)])
        self.assertNotIn(((1, 2, 1), "右"), tower.neighbors[(1, 1, 1)])
        self.assertNotIn(((1, 0, 1), "左"), tower.neighbors[(1, 1, 1)])

        sol, _ = solve_tower(tower, seconds=2, width=60)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, _ = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.at, tower.exit_at)
        self.assertEqual(fin.attack, 11)

        forged = [
            recs[0],
            dict(
                recs[0],
                起格=(1, 2, 0),
                步行=[{"方向": "左", "踏入": (1, 1, 0), "抵达": (1, 1, 0)}],
            ),
        ]
        with self.assertRaises(ValueError):
            tower.verify_records(forged, require_economy=True)

        libs_dir = self.root / "libs"
        libs_dir.mkdir(exist_ok=True)
        (libs_dir / "maps.js").write_text(
            "maps.prototype._canMoveHero_checkCannotInOut = function (number, name, direction) {\n"
            "    return core.inArray((this.getBlockByNumber(number).event || {})[name], direction);\n"
            "};\n",
            encoding="utf-8",
        )
        self.edit("maps.js", "cannotIn: ['right']", "cannotIn: ['left']")
        tower_v26 = load_h5mota(self.root)
        self.assertIn(((1, 1, 0), "右"), tower_v26.neighbors[(1, 0, 0)])
        self.assertNotIn(((1, 1, 0), "左"), tower_v26.neighbors[(1, 2, 0)])

        self.edit(
            "maps.js",
            "305: {cls: 'terrains', id: 'grass', canPass: true},",
            "305: {cls: 'terrains', id: 'ski', trigger: 'ski', canPass: true},",
        )
        self.assert_unsupported(r"bgmap")

    def test_s2_add_point_choices_lifewand_and_forged_oracle_rejection(self):
        self.edit("data.js", "floorIds: ['F1', 'F2']", "floorIds: ['F1']")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,", "hp: 50, atk: 10, def: 12, mdef: 0,")
        self.edit(
            "data.js",
            "values: {redGem: 1, redPotion: 4,},",
            "values: {redGem: 1, redPotion: 4,}, flags: {enableAddPoint: true},",
        )
        self.edit(
            "items.js",
            "yellowKey: {cls: 'tools', name: '黄钥匙'},",
            "yellowKey: {cls: 'tools', name: '黄钥匙'},\n"
            "            lifeWand: {\n"
            "                cls: 'tools', name: '生命魔杖',\n"
            "                useItemEvent: [\n"
            "                    {type: 'function', function: \"function() { core.addItem('lifeWand', 1); }\"},\n"
            "                    {type: 'input', text: '输入使用数量'},\n"
            "                    {type: 'if', condition: 'flag:input <= item:lifeWand', true: [\n"
            "                        {type: 'if', condition: 'flag:input >= 0', true: [\n"
            "                            {type: 'setValue', name: 'item:lifeWand', operator: '-=', value: 'flag:input'},\n"
            "                            {type: 'setValue', name: 'status:hp', operator: '+=', value: 'flag:input * 100'},\n"
            "                        ]},\n"
            "                    ]},\n"
            "                ],\n"
            "            },",
        )
        self.write("events.js", """var events_fixture = {
            commonEvent: {
                '加点事件': [
                    {
                        type: 'choices',
                        choices: [
                            {text: '攻击+1', action: [{type: 'setValue', name: 'status:atk', operator: '+=', value: '1*flag:arg1'}]},
                            {text: '防御+2', action: [{type: 'setValue', name: 'status:def', operator: '+=', value: '2*flag:arg1'}]},
                            {text: '魔防+10', action: [{type: 'setValue', name: 'status:mdef', operator: '+=', value: '10*flag:arg1'}]},
                            {text: '生命+50', action: [{type: 'setValue', name: 'status:hp', operator: '+=', value: '50*flag:arg1'}]},
                        ],
                    },
                ],
            },
        };""")
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '加点史莱姆', hp: 20, atk: 10, def: 5, money: 0, exp: 0, point: 5, special: 0},
            boss: {name: '试炼魔王', hp: 10, atk: 12, def: 14, money: 0, exp: 0, point: 0, special: [22], damage: 120},
        };""")
        self.write("floors/F1.js", """main.floors.F1 = {
            floorId: 'F1', title: '1F', name: '1', width: 4, height: 1,
            map: [[0, 101, 201, 202]],
            events: {
                '1,0': [
                    {type: 'setValue', name: 'item:lifeWand', operator: '+=', value: '3'},
                    {type: 'hide', remove: true},
                ],
            },
            afterBattle: {
                '3,0': [
                    {type: 'setValue', name: 'status:hp', operator: '+=', value: '(item:lifeWand*1000000)'},
                    {type: 'win', reason: ''},
                ],
            },
            changeFloor: {},
        };""")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S2_spatial_or_tool_static", audit)
        self.assertIn("addPoint=1", audit["reasons"])
        self.assertIn("lifeWand=3", audit["reasons"])

        tower = load_h5mota(self.root)
        self.assertEqual(tower.wand_heal, 100)
        self.assertEqual(tower.win_wand_bonus, 1000000)
        sol, _ = solve_tower(tower, seconds=3, width=60)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, counts, min_hp = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.wands, 2)
        self.assertEqual(fin.hp, 2000030)
        self.assertEqual(counts.get("use_wand"), 1)
        self.assertGreaterEqual(min_hp, 1)

        bad_choice = [dict(r) for r in recs]
        for r in bad_choice:
            if "加点选项" in r:
                r["加点选项"] = 99
                break
        with self.assertRaisesRegex(ValueError, "invalid battle choice"):
            tower.verify_records(bad_choice, require_economy=True)

        bad_wand = [dict(r) for r in recs]
        for r in bad_wand:
            if "生命魔杖" in r:
                r["生命魔杖"] = r["生命魔杖"] + 1
                break
        with self.assertRaisesRegex(ValueError, "wand state differs"):
            tower.verify_records(bad_wand, require_economy=True)

    def test_corpus_point_practice_solves_and_verifies(self):
        corpus_dir = Path(__file__).resolve().parents[1] / "魔塔大集合" / "h5mota" / "point_practice" / "加点练习小塔"
        if not corpus_dir.is_dir():
            self.skipTest("Local point_practice corpus not present")
        audit = screen_h5mota_project(corpus_dir)
        self.assertEqual(audit["tier"], "S2_spatial_or_tool_static", audit)
        tower = load_h5mota(corpus_dir)
        sol, _ = solve_tower(tower, seconds=15.0)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, min_hp = tower.verify_records(recs, require_economy=True)
        self.assertGreaterEqual(min_hp, 1)
        self.assertGreaterEqual(fin.wands, 30)
        self.assertGreaterEqual(fin.hp, 30_000_000_000)

    def test_null_level_choose_shops_enemy_null_and_start_text_init(self):
        self.edit(
            "data.js",
            "firstData: {",
            "firstData: { shops: null, flags: {statusBarItems: null},",
        )
        self.edit(
            "data.js",
            "floorIds: ['F1', 'F2']}",
            "floorIds: ['F1', 'F2'], levelChoose: null}",
        )
        self.edit(
            "data.js",
            "startText: ['Math.random() appears in dialogue only'],",
            "startText: ['Welcome', {type: 'setValue', name: 'status:hp', value: '55'}, {type: 'setValue', name: 'item:yellowKey', value: '2'}],",
        )
        self.edit(
            "enemys.js",
            "atk: 3, def: 0, money: 9, exp: 4,",
            "atk: null, def: null, money: null, exp: null,",
        )
        tower = load_h5mota(self.root)
        self.assertEqual(tower.initial.hp, 55)
        self.assertEqual(tower.initial.keys[0], 2)

    def test_s2_pincer_hatred_snipe_and_self_destruct_solve_and_verify(self):
        self.edit("data.js", "floorIds: ['F1', 'F2']", "floorIds: ['F1']")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,", "hp: 100, atk: 20, def: 10, mdef: 0,")
        self.edit("data.js", "values: {redGem: 1, redPotion: 4,},", "values: {redGem: 1, redPotion: 60, hatred: 10},")
        self.edit(
            "maps.js",
            "202: {cls: 'enemys', id: 'boss'},",
            "202: {cls: 'enemys', id: 'boss'},\n"
            "            203: {cls: 'enemys', id: 'pincerA'},\n"
            "            204: {cls: 'enemys', id: 'hatredMob'},\n"
            "            205: {cls: 'enemys', id: 'snipeMob'},\n"
            "            206: {cls: 'enemys', id: 'sdMob'},",
        )
        self.write("enemys.js", """var enemys_fixture = {
            pincerA: {name: '夹击怪', hp: 20, atk: 12, def: 0, money: 0, exp: 0, special: [16]},
            hatredMob: {name: '仇恨怪', hp: 20, atk: 12, def: 0, money: 0, exp: 0, special: [17]},
            snipeMob: {name: '阻击怪', hp: 20, atk: 12, def: 0, money: 0, exp: 0, special: [18], damage: 10},
            sdMob: {name: '自爆怪', hp: 20, atk: 10, def: 0, money: 0, exp: 0, special: [19]},
            boss: {name: '终点魔王', hp: 40, atk: 20, def: 0, money: 0, exp: 0, special: [17]},
        };""")
        self.write("floors/F1.js", """main.floors.F1 = {
            floorId: 'F1', title: '1F', name: '1', width: 6, height: 3,
            map: [
                [0, 203, 0, 205, 0, 202],
                [0,   0, 204, 0, 206, 31],
                [0, 203, 0,   0, 0,   0],
            ],
            events: {},
            afterBattle: {'5,0': [{type: 'win', reason: ''}]},
            changeFloor: {},
        };""")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["tier"], "S2_spatial_or_tool_static", audit)
        tower = load_h5mota(self.root)
        self.assertTrue(tower.pincer_source_mask)
        self.assertTrue(tower.uses_hatred_state)
        self.assertTrue(tower.uses_snipe_state)
        self.assertTrue(tower.uses_dynamic_walk)

        sol, _ = solve_tower(tower, seconds=4.0, width=80)
        self.assertIsNotNone(sol)
        recs = tower.unpack_route(sol)
        fin, _, min_hp = tower.verify_records(recs, require_economy=True)
        self.assertEqual(fin.at, tower.exit_at)
        self.assertGreaterEqual(min_hp, 1)

    def test_s2_preview_only_shop_must_enable_false_ignored(self):
        self.edit("data.js", "floorIds: ['F1', 'F2']", "floorIds: ['F1']")
        self.edit(
            "data.js",
            "startText: ['Math.random() appears in dialogue only'],",
            "startText: ['Math.random() appears in dialogue only'],\n"
            "                shops: [{id: 'previewShop', text: '预览商店', mustEnable: false, choices: [{text: '攻击+1', need: '20', effect: 'status:atk+=1'}]}],",
        )
        self.write("floors/F1.js", """main.floors.F1 = {
            floorId: 'F1', title: '1F', name: '1', width: 2, height: 1,
            map: [[0, 202]],
            events: {},
            afterBattle: {'1,0': [{type: 'win', reason: ''}]},
            changeFloor: {},
        };""")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,", "hp: 100, atk: 20, def: 10, mdef: 0,")
        audit = screen_h5mota_project(self.root)
        self.assertEqual(audit["shops_count"], 0, audit)
        tower = load_h5mota(self.root)
        self.assertEqual(len(tower.shops), 0)

    def test_corpus_wucengxiaota_screens_and_loads_s2_phase3(self):
        corpus_dir = Path(__file__).resolve().parents[1] / "魔塔大集合" / "h5mota" / "wucengxiaota"
        if not corpus_dir.is_dir():
            self.skipTest("Local wucengxiaota corpus not present")
        audit = screen_h5mota_project(corpus_dir)
        self.assertEqual(audit["tier"], "S2_spatial_or_tool_static", audit)
        tower = load_h5mota(corpus_dir)
        self.assertEqual(tower.sentries.bit_count(), 5)
        self.assertTrue(tower.uses_dynamic_walk)
        self.assertTrue(tower.uses_hatred_state)
        self.assertTrue(tower.uses_snipe_state)
        self.assertTrue(tower.pincer_source_mask)

    def test_s2_pure_hp_scale_bridge_not_pruned_when_unlocking(self):
        from mota.ir import EventIR, State, StaticTowerIR

        # Case 1: Pure HP x2 scale bridges a 60-dmg lava cell to the boss (40*2=80 <= 100).
        t1 = StaticTowerIR(
            name="scale_bridge_direct",
            cells={(0, x, 0) for x in range(4)},
            portals={},
            events=(
                EventIR(0, (0, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "hp_x2_bridge"),
                EventIR(1, (0, 3, 0), "monster", (5, 0, 0, 0, 0, 0, 1), "boss"),
            ),
            initial=State(at=(0, 0, 0), hp=100, attack=10, defense=0, ward=0, keys=(0, 0, 0), done=0),
            boss_at=(0, 3, 0),
            exit_at=(0, 3, 0),
            cell_hazards={(0, 1, 0): (60, ())},
        )
        sol1, _ = solve_tower(t1, seconds=3.0)
        self.assertIsNotNone(sol1)
        f1, _, mh1 = t1.verify_records(t1.unpack_route(sol1), require_economy=True)
        self.assertEqual(f1.hp, 80)
        self.assertGreaterEqual(mh1, 1)

        # Case 2: Same bridge with a +50 leaf potion bank (150-120=30 -> 60 <= 150).
        t2 = StaticTowerIR(
            name="scale_bridge_with_bank",
            cells={(0, x, 0) for x in range(5)},
            portals={},
            events=(
                EventIR(0, (0, 0, 0), "hp", 50, "leaf_potion"),
                EventIR(1, (0, 3, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "hp_x2_bank_bridge"),
                EventIR(2, (0, 4, 0), "monster", (5, 0, 0, 0, 0, 0, 1), "boss"),
            ),
            initial=State(at=(0, 1, 0), hp=100, attack=10, defense=0, ward=0, keys=(0, 0, 0), done=0),
            boss_at=(0, 4, 0),
            exit_at=(0, 4, 0),
            cell_hazards={(0, 2, 0): (120, ())},
        )
        sol2, _ = solve_tower(t2, seconds=3.0)
        self.assertIsNotNone(sol2)
        f2, _, mh2 = t2.verify_records(t2.unpack_route(sol2), require_economy=True)
        self.assertEqual(f2.hp, 60)
        self.assertGreaterEqual(mh2, 1)

    def test_s2_hp_scale_not_deferred_by_optional_door_with_spare_key(self):
        from mota.ir import EventIR, State, StaticTowerIR

        # Hero has 1 yellow key needed for the boss door after a 150-dmg hazard.
        # An optional yellow door at (0, 0, 0) leads only to an empty dead-end and
        # does not gate any scale or mandatory key; it must not block taking the
        # 2x HP scale at (0, 2, 0).
        tower = StaticTowerIR(
            name="scale_optional_door_not_blocking",
            cells={(0, x, 0) for x in range(6)} | {(0, 0, 1)},
            portals={},
            events=(
                EventIR(0, (0, 0, 0), "door", 0, "optional_yellow_door"),
                EventIR(1, (0, 2, 0), "scale", (2, 1, 1, 1, 1, 1, 1, 1), "hp_x2"),
                EventIR(2, (0, 4, 0), "door", 0, "boss_yellow_door"),
                EventIR(3, (0, 5, 0), "monster", (5, 0, 0, 0, 0, 0, 1), "boss"),
            ),
            initial=State(at=(0, 1, 0), hp=100, attack=10, defense=0, ward=0, keys=(1, 0, 0), done=0),
            boss_at=(0, 5, 0),
            exit_at=(0, 5, 0),
            cell_hazards={(0, 3, 0): (150, ())},
        )
        sol, _ = solve_tower(tower, seconds=3.0)
        self.assertIsNotNone(sol)
        final, _, min_hp = tower.verify_records(tower.unpack_route(sol), require_economy=True)
        self.assertEqual(final.hp, 50)
        self.assertEqual(final.keys[0], 0)
        self.assertGreaterEqual(min_hp, 1)

    def test_h2_ui_plugin_whitelist_cannot_in_v27_and_autoevent_boundaries(self):
        from mota.ir import UnsupportedTowerError

        def write_proj(root, *, plugins_js=None, maps_js=None, floors=None, floor_ids=("F1",)):
            proj = root / "project"
            (proj / "floors").mkdir(parents=True, exist_ok=True)
            (proj / "data.js").write_text(
                f"""var data_a1e2fb4a_e986_4524_b0da_9b7ba7c0874d = {{
    main: {{ floorIds: {list(floor_ids)!r} }},
    firstData: {{
        title: "H2 Test", name: "h2_test", version: "Ver 2.7.3", floorId: "{floor_ids[0]}",
        hero: {{ loc: {{ x: 0, y: 0 }}, hp: 100, atk: 20, def: 10, mdef: 0, money: 0, exp: 0,
                items: {{ keys: {{ yellowKey: 0, blueKey: 0, redKey: 0 }}, constants: {{}}, tools: {{}} }}, flags: {{}} }},
        values: {{ redGem: 1, blueGem: 1, greenGem: 1, redPotion: 10 }}, flags: {{}}, shops: []
    }}
}};""",
                encoding="utf-8",
            )
            (proj / "items.js").write_text(
                """var items_296f5d02_12fd_4166_a7c1_b5e830c9ee3a = {
    yellowKey: { cls: "tools", name: "黄钥匙" }, blueKey: { cls: "tools", name: "蓝钥匙" }, redKey: { cls: "tools", name: "红钥匙" }
};""",
                encoding="utf-8",
            )
            (proj / "enemys.js").write_text(
                """var enemys_fcae963b_31c9_42b4_b48c_bb48d09f3f80 = {
    boss: { name: "魔王", hp: 20, atk: 10, def: 0, money: 0, exp: 0, special: 0 },
    sentry: { name: "守卫", hp: 10, atk: 10, def: 0, money: 0, exp: 0, special: 0 }
};""",
                encoding="utf-8",
            )
            (proj / "events.js").write_text(
                "var events_c12a15a8_c380_4b28_8144_256cba95f760 = { commonEvent: {} };",
                encoding="utf-8",
            )
            (proj / "maps.js").write_text(
                maps_js
                or """var maps_90f36752_8815_4be8_b32b_d7fad1d0542e = {
    85: { cls: "terrains", id: "specialDoor", canPass: false, trigger: "openDoor" },
    201: { cls: "enemys", id: "sentry" },
    202: { cls: "enemys", id: "boss" }
};""",
                encoding="utf-8",
            )
            (proj / "plugins.js").write_text(
                plugins_js or "var plugins_bb40132b_638b_4a9f_b028_d3fe47acc8d1 = { init: function () {} };",
                encoding="utf-8",
            )
            if floors is None:
                floors = {
                    "F1": """main.floors.F1 = {
    floorId: "F1", title: "1F", name: "1", width: 3, height: 1,
    map: [[0, 0, 202]], events: {}, afterBattle: { "2,0": [{ type: "win", reason: "" }] }, changeFloor: {}
};"""
                }
            for fid, src in floors.items():
                (proj / "floors" / f"{fid}.js").write_text(src, encoding="utf-8")
            return root

        # H2-1a: core aliasing inside setStatusBarInnerHTML must be rejected
        with tempfile.TemporaryDirectory() as td:
            root = write_proj(
                Path(td),
                plugins_js="""var plugins_bb40132b_638b_4a9f_b028_d3fe47acc8d1 = {
    init: function () {
        core.utils.setStatusBarInnerHTML = function (name, value) {
            var c = core; c.openDoor(1, 0); return value;
        };
    }
};""",
            )
            self.assertEqual(screen_h5mota_project(root)["tier"], "S2_gimmick_or_unsupported")
            with self.assertRaises(UnsupportedTowerError):
                load_h5mota(root)

        # H2-1b: direct enemy stat mutation in _getCurrentEnemys_sort must be rejected
        with tempfile.TemporaryDirectory() as td:
            root = write_proj(
                Path(td),
                plugins_js="""var plugins_bb40132b_638b_4a9f_b028_d3fe47acc8d1 = {
    init: function () {
        core.enemys._getCurrentEnemys_sort = function (a, b) { a.hp = 1; return 0; };
    }
};""",
            )
            self.assertEqual(screen_h5mota_project(root)["tier"], "S2_gimmick_or_unsupported")
            with self.assertRaises(UnsupportedTowerError):
                load_h5mota(root)

        # H2-2: v2.7+ overlapping cannotOut/cannotIn without libs/maps.js must preserve v2.7+ direction
        with tempfile.TemporaryDirectory() as td:
            root = write_proj(
                Path(td),
                maps_js="""var maps_90f36752_8815_4be8_b32b_d7fad1d0542e = {
    90: { cls: "terrains", id: "lBarrier", canPass: true, cannotOut: ["up"], cannotIn: ["up", "left"] },
    202: { cls: "enemys", id: "boss" }
};""",
                floors={
                    "F1": """main.floors.F1 = {
    floorId: "F1", title: "1F", name: "1", width: 3, height: 3,
    map: [[0, 0, 0], [0, 90, 0], [0, 0, 202]],
    events: {}, afterBattle: { "2,2": [{ type: "win", reason: "" }] }, changeFloor: {}
};"""
                },
            )
            tower = load_h5mota(root)
            self.assertIn(((1, 0, 1), (1, 1, 1)), tower.blocked_moves)
            self.assertNotIn(((1, 2, 1), (1, 1, 1)), tower.blocked_moves)

        # H2-3a: autoEvent openDoor with needKey=true must be rejected
        with tempfile.TemporaryDirectory() as td:
            root = write_proj(
                Path(td),
                floors={
                    "F1": """main.floors.F1 = {
    floorId: "F1", title: "1F", name: "1", width: 4, height: 1,
    map: [[0, 201, 85, 202]], events: {},
    afterBattle: { "1,0": [{ type: "setValue", name: "flag:s1", operator: "+=", value: "1" }], "3,0": [{ type: "win", reason: "" }] },
    autoEvent: { "2,0": { "0": { condition: "flag:s1==1", currentFloor: true, priority: 0, delayExecute: false, multiExecute: false, data: [{ type: "openDoor", loc: [2, 0], needKey: true }] } } },
    changeFloor: {}
};"""
                },
            )
            self.assertEqual(screen_h5mota_project(root)["tier"], "S2_gimmick_or_unsupported")
            with self.assertRaises(UnsupportedTowerError):
                load_h5mota(root)

        # H2-3b: autoEvent with currentFloor=true on F2 opening a door on F1 must be rejected
        with tempfile.TemporaryDirectory() as td:
            root = write_proj(
                Path(td),
                floor_ids=("F1", "F2"),
                floors={
                    "F1": """main.floors.F1 = {
    floorId: "F1", title: "1F", name: "1", width: 4, height: 1,
    map: [[0, 201, 85, 202]], events: {},
    afterBattle: { "1,0": [{ type: "setValue", name: "flag:s1", operator: "+=", value: "1" }], "3,0": [{ type: "win", reason: "" }] },
    changeFloor: {}
};""",
                    "F2": """main.floors.F2 = {
    floorId: "F2", title: "2F", name: "2", width: 2, height: 1,
    map: [[0, 0]], events: {},
    autoEvent: { "0,0": { "0": { condition: "flag:s1==1", currentFloor: true, priority: 0, delayExecute: false, multiExecute: false, data: [{ type: "openDoor", loc: [2, 0], floorId: "F1" }] } } },
    changeFloor: {}
};""",
                },
            )
            self.assertEqual(screen_h5mota_project(root)["tier"], "S2_gimmick_or_unsupported")
            with self.assertRaises(UnsupportedTowerError):
                load_h5mota(root)

    def test_h6_ui_hook_mutations_version_combat_and_start_text_hardening(self):
        from mota.adapters.h5mota import _enemy, _is_pure_ui_hook_body

        # H6-1: allow_mutation=False must reject Object.assign/delete/defineProperty/array mutators/computed calls
        for payload in (
            "{ Object.assign(a, {hp: 1}); return 0; }",
            "{ delete a.hp; return 0; }",
            "{ Object.defineProperty(a, 'hp', {value: 1}); return 0; }",
            "{ a.special.push(2); return 0; }",
            "{ a.special.splice(0, 1); return 0; }",
            "{ Object['assign'](a, {hp: 1}); return 0; }",
            "{ (0, Object['assign'])(a, {hp: 1}); return 0; }",
        ):
            self.assertFalse(_is_pure_ui_hook_body(payload, frozenset(), allow_mutation=False), payload)
        # Positive control: pure comparator still accepted
        self.assertTrue(_is_pure_ui_hook_body("{ return a.damage - b.damage; }", frozenset(), allow_mutation=False))

        # H6-1 E2E: init plugin mutating enemy via Object.assign inside _getCurrentEnemys_sort must be rejected
        self.write(
            "plugins.js",
            "var plugins_fixture = {\n"
            "  init: function () {\n"
            "    core.enemys._getCurrentEnemys_sort = function (a, b) {\n"
            "      Object.assign(a, {hp: 1});\n"
            "      return 0;\n"
            "    };\n"
            "  }\n"
            "};\n",
        )
        with self.assertRaises(UnsupportedTowerError):
            load_h5mota(self.root)
        self.write("plugins.js", "var plugins_fixture = {};\n")

        # H6-2: v2.8+ unconditionally halves hatred on special 17 even if flags.hatredDecrease is false
        self.edit(
            "data.js",
            "values: {redGem: 1, redPotion: 4,},",
            "values: {redGem: 1, redPotion: 4,}, flags: {hatredDecrease: false},",
        )
        tower_v210 = load_h5mota(self.root)
        self.assertTrue(tower_v210.hatred_halve)
        self.edit(
            "data.js",
            "values: {redGem: 1, redPotion: 4,}, flags: {hatredDecrease: false},",
            "values: {redGem: 1, redPotion: 4,},",
        )

        # H6-3: special 22 reads enemy.damage by default, or enemy.fixedDamage when functions.js specifies it
        e_a = _enemy({"hp": 100, "atk": 10, "def": 0, "special": [22], "fixedDamage": 0, "damage": 50}, "test", {})
        self.assertEqual(e_a[9][4], 50)
        e_b = _enemy({"hp": 100, "atk": 10, "def": 0, "special": [22], "fixedDamage": 50}, "test", {})
        self.assertEqual(e_b[9][4] if len(e_b) > 9 and len(e_b[9]) >= 5 else 0, 0)
        e_c = _enemy(
            {"hp": 100, "atk": 10, "def": 0, "special": [22], "fixedDamage": 100},
            "test", {}, special22_field="fixedDamage",
        )
        self.assertEqual(e_c[9][4], 100)
        corpus_24 = Path(__file__).resolve().parents[1] / "魔塔大集合" / "h5mota" / "24" / "dist"
        if corpus_24.is_dir():
            t24 = load_h5mota(corpus_24)
            brown = [e for e in t24.events if e.kind == "monster" and e.name == "麻衣法师"]
            red = [e for e in t24.events if e.kind == "monster" and e.name == "红衣法师"]
            self.assertTrue(brown and red)
            self.assertEqual(brown[0].value[9][4], 100)
            self.assertEqual(red[0].value[9][4], 300)

        # H6-4: legacy v2.6 / v2.8 special 11 reads enemy.value only, never enemy.vampire
        e_v28 = _enemy({"hp": 100, "atk": 10, "def": 0, "special": [11], "vampire": 0.5, "value": 0.2}, "test", {}, legacy_v28=True)
        e_v26 = _enemy({"hp": 100, "atk": 10, "def": 0, "special": [11], "vampire": 0.5, "value": 0.2}, "test", {}, legacy_v26=True)
        e_v29 = _enemy({"hp": 100, "atk": 10, "def": 0, "special": [11], "vampire": 0.5, "value": 0.2}, "test", {})
        self.assertAlmostEqual(e_v28[9][5], 0.2)
        self.assertAlmostEqual(e_v26[9][5], 0.2)
        self.assertAlmostEqual(e_v29[9][5], 0.5)

        # H6-5: startText gameplay flags must not be silently swallowed
        orig_data = (self.root / "project" / "data.js").read_text(encoding="utf-8")
        for flag_name, flag_val in (
            ("flag:hatred", "500"),
            ("flag:skill", "1"),
            ("flag:poison", "true"),
            ("flag:__extraTurn__", "10"),
        ):
            self.write(
                "data.js",
                orig_data.replace(
                    "startText: ['Math.random() appears in dialogue only'],",
                    f"startText: [{{type: 'setValue', name: '{flag_name}', value: '{flag_val}'}}],",
                ),
            )
            with self.assertRaises(UnsupportedTowerError, msg=f"{flag_name}={flag_val}"):
                load_h5mota(self.root)

        # H6-6: startText confirm.no arbitrary core.addItem/hideBlock must be rejected
        self.write(
            "data.js",
            orig_data.replace(
                "startText: ['Math.random() appears in dialogue only'],",
                "startText: [{type: 'confirm', text: 'Skip?', yes: [], no: [{type: 'function', function: \"function(){ core.addItem('yellowKey', 99); core.hideBlock(1, 0); }\"}]}],",
            ),
        )
        with self.assertRaises(UnsupportedTowerError):
            load_h5mota(self.root)
        self.write("data.js", orig_data)

    def test_debuff_wines_inert_in_static_tower_and_tampered_rejected(self):
        self.edit(
            "items.js",
            "redPotion: {cls: 'items', name: '红血瓶'},",
            "redPotion: {cls: 'items', name: '红血瓶'},\n"
            "poisonWine: {cls: 'tools', name: '解毒药水', useItemEffect: \"core.triggerDebuff('remove', 'poison');\", canUseItemEffect: \"core.hasFlag('poison');\"},\n"
            "weakWine: {cls: 'tools', name: '解衰药水', useItemEffect: \"core.triggerDebuff('remove', 'weak');\", canUseItemEffect: \"core.hasFlag('weak');\"},\n"
            "curseWine: {cls: 'tools', name: '解咒药水', useItemEffect: \"core.triggerDebuff('remove', 'curse');\", canUseItemEffect: \"core.hasFlag('curse');\"},\n"
            "superWine: {cls: 'tools', name: '万能药水', useItemEffect: \"core.triggerDebuff('remove', ['poison', 'weak', 'curse']);\", canUseItemEffect: \"core.hasFlag('poison');\"},",
        )
        self.edit(
            "maps.js",
            "31: {cls: 'items', id: 'redGem'},",
            "31: {cls: 'items', id: 'redGem'},\n"
            "61: {cls: 'items', id: 'poisonWine'},\n"
            "62: {cls: 'items', id: 'weakWine'},\n"
            "63: {cls: 'items', id: 'curseWine'},\n"
            "64: {cls: 'items', id: 'superWine'},",
        )
        self.edit(
            "floors/F1.js",
            "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
            "map: [[0,21,81,31,27,201,87], [61,62,63,64,1,101,1]],",
        )
        tower = load_h5mota(self.root)
        wine_events = [e for e in tower.events if e.kind == "item" and e.value in ("poisonWine", "weakWine", "curseWine", "superWine")]
        self.assertEqual(len(wine_events), 4)
        self.assertFalse(tower.uses_tool_state)
        sol, _ = solve_tower(tower, seconds=2, width=80)
        self.assertIsNotNone(sol)
        records = tower.unpack_route(sol)
        fin, _, _ = tower.verify_records(records, require_economy=True)
        self.assertEqual(fin.at, tower.exit_at)

        # Tampered poisonWine with custom stat/HP effect must still be strictly rejected.
        self.edit(
            "items.js",
            "useItemEffect: \"core.triggerDebuff('remove', 'poison');\"",
            "useItemEffect: \"core.triggerDebuff('remove', 'poison'); core.status.hero.hp += 999;\"",
        )
        with self.assertRaises(UnsupportedTowerError):
            load_h5mota(self.root)

    def test_one_time_static_tools_solve_and_anti_forgery_verify(self):
        # superPotion (hp *= 2) + custom static ATK elixir (atk += 5)
        self.edit(
            "items.js",
            "redPotion: {cls: 'items', name: '红血瓶'},",
            "redPotion: {cls: 'items', name: '红血瓶'},\n"
            "superPotion: {cls: 'tools', name: '圣水', useItemEffect: \"core.status.hero.hp *= 2;core.playSound('回血');\", canUseItemEffect: 'true'},\n"
            "atkElixir: {cls: 'tools', name: '力量药水', useItemEffect: 'core.status.hero.atk += 5;', canUseItemEffect: 'true'},",
        )
        self.edit(
            "maps.js",
            "31: {cls: 'items', id: 'redGem'},",
            "31: {cls: 'items', id: 'redGem'},\n"
            "65: {cls: 'items', id: 'superPotion'},\n"
            "66: {cls: 'items', id: 'atkElixir'},",
        )
        # Boss requires both atkElixir (+5 atk -> 8+3=11 > def 10) and superPotion (double HP to survive)
        self.write("enemys.js", """var enemys_fixture = {
            slime: {name: '守卫', hp: 4, atk: 3, def: 0, money: 9, exp: 4, special: 0},
            boss: {name: '魔王', hp: 30, atk: 12, def: 10, special: 0},
        };""")
        self.edit("data.js", "hp: 20, atk: 3, def: 2, mdef: 1,", "hp: 20, atk: 5, def: 2, mdef: 0,")
        self.edit(
            "floors/F1.js",
            "map: [[0,21,81,31,27,201,87], [1,1,1,1,1,101,1]],",
            "map: [[0,21,81,31,27,201,87], [65,66,1,1,1,101,1]],",
        )
        tower = load_h5mota(self.root)
        self.assertTrue(tower.uses_tool_state)
        self.assertTrue(tower.uses_s2_spatial)
        self.assertEqual(len(tower.tool_defs), 2)
        sol, _ = solve_tower(tower, seconds=3, width=100)
        self.assertIsNotNone(sol)
        records = tower.unpack_route(sol)
        fin, counts, _ = tower.verify_records(records, require_economy=True)
        self.assertEqual(fin.at, tower.exit_at)
        self.assertGreaterEqual(counts["use_tool"], 1)

        # Anti-forgery 1: using a tool before picking it up must fail.
        use_idx = next(i for i, r in enumerate(records) if r["类别"] == "use_tool")
        forged_early = [dict(records[use_idx], 步行=[], 起格=tower.initial.at, 事件位置=tower.initial.at, 结算落点=tower.initial.at)] + records
        with self.assertRaises(ValueError):
            tower.verify_records(forged_early, require_economy=True)

        # Anti-forgery 2: double-using a 1-use tool must fail.
        forged_dup = records[:use_idx + 1] + [dict(records[use_idx], 步行=[])] + records[use_idx + 1:]
        with self.assertRaises(ValueError):
            tower.verify_records(forged_dup, require_economy=True)

        # Anti-forgery 3: tampering with 道具库存 must fail.
        forged_inv = [dict(r) for r in records]
        forged_inv[use_idx]["道具库存"] = (99, 99)
        with self.assertRaises(ValueError):
            tower.verify_records(forged_inv, require_economy=True)

        # Anti-forgery 4: use_tool record on a tower without uses_tool_state must fail.
        plain_tower = StaticTowerIR(
            "plain_no_tools",
            {(1, 0, 0), (1, 1, 0)},
            {},
            [EventIR(1, (1, 1, 0), "goal", None, "终点")],
            IRState(at=(1, 0, 0), hp=10, attack=5, defense=5, ward=0, xp=0, rank=0, keys=(0, 0, 0, 0), done=0),
            (1, 1, 0),
            (1, 1, 0),
            objective="reach_goal",
        )
        forged_plain = [
            {
                "步行": [], "起格": (1, 0, 0), "接触方向": "self", "事件位置": (1, 0, 0),
                "事件ID": -1, "事件": "圣水", "类别": "use_tool", "花费": 1, "货币": "superPotion",
                "HP变化": 10, "HP": 20, "攻": 5, "防": 5, "魔防": 0, "EXP": 0, "境界": 0,
                "钥匙": (0, 0, 0, 0), "结算落点": (1, 0, 0),
            }
        ]
        with self.assertRaises(ValueError):
            plain_tower.verify_records(forged_plain, require_economy=True)

    def test_h5mota_51_plugins_and_functions_pass_full_screening_fail_closed(self):
        root51 = Path(__file__).resolve().parents[1] / "魔塔大集合" / "h5mota" / "51"
        if not root51.is_dir():
            self.skipTest("Local h5mota 51 corpus not present")
        audit = screen_h5mota_project(root51)
        self.assertIsNone(audit["parse_error"])
        self.assertIsNone(audit["custom_combat_formula"])
        self.assertEqual(audit["total_maps"], 51)
        self.assertEqual(audit["playable_maps"], 51)
        self.assertIsNone(audit["nonstandard_gimmick"])
        # Verify all 9 spatial tools of classic 50F extract without ID hardcoding.
        from mota.adapters.h5mota import _Project
        from mota.h5_spatial_tools import extract_spatial_tool_spec
        proj = _Project(root51)
        data = proj.read("data")
        items = proj.read("items")
        extracted = {
            iid: extract_spatial_tool_spec(iid, item, flags=data.get("flags", {}), values=data.get("values", {}))
            for iid, item in items.items()
            if isinstance(item, dict)
        }
        for req_id in ("snow", "pickaxe", "icePickaxe", "bomb", "centerFly", "upFly", "downFly", "earthquake", "centerFly3"):
            self.assertIsNotNone(extracted.get(req_id), f"missing spatial spec for {req_id}")
        # Verify combat-formula plugin override remains strictly Fail-Closed.
        root_hell = Path(__file__).resolve().parents[1] / "魔塔大集合" / "h5mota" / "OneStepToHell" / "如沐东风一夜登天"
        if root_hell.is_dir():
            hell_audit = screen_h5mota_project(root_hell)
            self.assertIn("getDamage", hell_audit["custom_combat_formula"] or "")







