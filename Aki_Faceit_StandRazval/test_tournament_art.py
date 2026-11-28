import tempfile, unittest
from pathlib import Path
from tournament_bracket_image import render_mvp_image, render_podium_image, render_bracket_image, render_results_image

class TournamentArtTests(unittest.TestCase):
    def test_mvp_png(self):
        data=render_mvp_image('Cup','Player',None,{'kills':5,'deaths':2,'assists':3,'matches':2})
        self.assertTrue(data.startswith(b'\x89PNG'))
    def test_podium_png(self):
        data=render_podium_image('Cup',[{'place':1,'name':'A','prize':'100'},{'place':2,'name':'B','prize':'50'},{'place':3,'name':'C','prize':'25'}])
        self.assertTrue(data.startswith(b'\x89PNG'))
    def test_results_png(self):
        self.assertTrue(render_results_image('Cup','date','pool',8,'MVP').startswith(b'\x89PNG'))
    def test_bracket_png(self):
        with tempfile.TemporaryDirectory() as d:
            p=render_bracket_image('Cup','2x2',[{'round_no':1,'match_no':1,'team_a_id':1,'team_b_id':2},{'round_no':1,'match_no':2,'team_a_id':3,'team_b_id':4},{'round_no':2,'match_no':1,'team_a_id':1,'team_b_id':3,'winner_team_id':1}],{1:'A',2:'B',3:'C',4:'D'},str(Path(d)/'br.png'))
            self.assertTrue(Path(p).exists())

if __name__=='__main__': unittest.main()
