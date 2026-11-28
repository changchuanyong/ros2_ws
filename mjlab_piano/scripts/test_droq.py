"""Focused DroQ update, replay, boundaries, and checkpoint tests."""
import io
import unittest

import torch
from torch import nn

from droq_core import Actor, DroQ, Replay, bellman_target, to_qdes


class DroQTest(unittest.TestCase):
  def setUp(self):
    torch.manual_seed(7)
    self.device = "cuda:0" if torch.cuda.is_available() else "cpu"

  def test_action_and_bellman(self):
    a = torch.tensor([-1., 0., 1.], device=self.device)
    torch.testing.assert_close(to_qdes(a, .064), a.new_tensor([0, .032, .064]))
    zero = a.new_zeros(3)
    out = bellman_target(zero, a.new_tensor([0, 1, 0]), a.new_tensor([0, 0, 1]), a.new_full((3,), 5.))
    torch.testing.assert_close(out, a.new_tensor([4., 0, 0]))

  def test_replay_owns_terminal_observation_and_wraps(self):
    replay = Replay(5, 1, 1, self.device)
    x = torch.arange(4., device=self.device).reshape(4, 1)
    y = x + 100
    done = x[:, 0] == 3
    replay.add(x, x, x[:, 0], y, done & False, done)
    y.zero_()  # a recycled simulator tensor must not mutate replay
    replay.add(x[:2] + 4, x[:2], x[:2, 0], x[:2] + 104, done[:2], done[:2])
    state = replay.state_dict()
    replay2 = Replay(5, 1, 1, self.device)
    replay2.load_state_dict(state)
    self.assertEqual((replay2.pos, replay2.size), (1, 5))
    self.assertEqual(replay2.slots[3][:, 0].tolist(), [105., 101., 102., 103., 104.])
    self.assertEqual(replay2.slots[5].tolist(), [0, 0, 0, 1, 0])
    self.assertTrue(all(t.device == x.device for t in replay2.sample(32)))

  def test_dropout_updates_and_checkpoint_reload(self):
    obs = torch.randn(32, 3, device=self.device)
    learner = DroQ(3, 1, self.device, (16, 16))
    self.assertTrue(all(q.training for q in learner.target.modules() if isinstance(q, nn.Dropout)))
    action, lp = learner.actor(obs)
    self.assertTrue(bool(torch.isfinite(lp).all()))
    self.assertLessEqual(action.abs().max().item(), 1)
    before = next(learner.target.parameters()).detach().clone()
    signal = torch.ones_like(lp)
    batch = (obs, action.detach(), signal, obs, signal * 0, signal * 0)
    self.assertTrue(bool(torch.isfinite(learner.update(batch)).all()))
    self.assertFalse(torch.equal(before, next(learner.target.parameters())))
    f = io.BytesIO()
    torch.save(learner.state_dict(), f)
    f.seek(0)
    checkpoint = torch.load(f, weights_only=True, map_location=self.device)
    restored = DroQ(3, 1, self.device, (16, 16))
    restored.load_state_dict(checkpoint)
    actor = Actor(3, 1, (16, 16)).to(self.device)
    actor.load_state_dict(checkpoint["actor"])
    torch.testing.assert_close(actor(obs, True)[0], learner.actor(obs, True)[0], rtol=0, atol=0)
    torch.manual_seed(42)
    expected = learner.update(batch)
    torch.manual_seed(42)
    actual = restored.update(batch)
    torch.testing.assert_close(expected, actual, rtol=0, atol=0)
    for a, b in zip(learner.actor.parameters(), restored.actor.parameters()):
      torch.testing.assert_close(a, b, rtol=0, atol=0)


if __name__ == "__main__":
  unittest.main()
